# Raspberry Pi Zero 2 W. The vc4 overlay, brcmfmac options and LED setting are
# from kelchm/rpi-nixos@bf5c9a4 modules/hardware/pi-zero-2w.nix. The SPI, USB and
# power-save settings are the kiln's own, from pi/boot/config.txt and README.md.
{
  lib,
  pkgs,
  nixos-raspberrypi,
  ...
}:
{
  imports = [
    nixos-raspberrypi.nixosModules.raspberry-pi-02.base
    nixos-raspberrypi.nixosModules.sd-image
    ./platform.nix
  ];

  hardware.raspberry-pi.config.all = {
    dt-overlays = {
      # This overlay stops a Zero 2 W booting (nvmd/nixos-raspberrypi#254).
      vc4-kms-v3d.enable = false;

      # SPI0 without kernel chip selects: Klipper drives the MAX31856's CS
      # (GPIO8) itself.
      spi0-0cs.enable = true;

      # The default dwc_otg USB driver wedges under Klipper's traffic.
      dwc2 = {
        enable = true;
        params.dr_mode = {
          enable = true;
          value = "host";
        };
      };
    };
    base-dt-params.audio.enable = false;
    options = {
      camera_auto_detect.enable = false;
      display_auto_detect.enable = false;
    };
  };
  boot.kernelModules = [ "spidev" ];

  # Raspberry Pi OS's WiFi driver options. The feature_disable bits move between
  # kernels: re-derive them from the driver's feature.h on a kernel bump.
  boot.extraModprobeConfig = ''
    options brcmfmac roamoff=1 feature_disable=0x282000
  '';

  # Only Raspberry Pi's own WiFi firmware (platform.nix), not the 880 MB of
  # everyone else's: a deploy has to fit through this board's WiFi.
  hardware.enableRedistributableFirmware = lib.mkForce false;
  hardware.wirelessRegulatoryDatabase = true;

  # WiFi power save adds 50-100 ms to every packet. A udev rule also covers
  # wlan0 coming back after wifi-recovery reloads the driver.
  services.udev.extraRules = ''
    ACTION=="add", SUBSYSTEM=="net", KERNEL=="wlan0", RUN+="${lib.getExe pkgs.iw} dev wlan0 set power_save off"
  '';

  boot.supportedFilesystems.zfs = lib.mkForce false;

  # Steady activity LED instead of the kernel's heartbeat.
  systemd.tmpfiles.rules = [
    "w /sys/class/leds/ACT/trigger - - - - default-on"
    "w /sys/class/leds/ACT/brightness - - - - 1"
  ];
}
