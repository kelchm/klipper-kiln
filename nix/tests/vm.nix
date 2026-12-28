# Boots the kiln role, secrets, WiFi and NetBird units in a VM with two networks:
# eth1 stands in for the kiln's WiFi, eth2 for NetBird. There are no USB boards,
# so Klippy itself never becomes ready here.
{
  pkgs,
  sops-nix,
  secrets,
  klippy,
}:
let
  # VMs have no CPU temperature, which the config reads.
  withFakeCpuTemperature =
    printerCfg:
    pkgs.runCommand "kiln-macro-config-vm" { } ''
      cp -r ${dirOf printerCfg} $out
      chmod -R u+w $out
      sed -i "s|${dirOf printerCfg}/|$out/|" $out/printer.cfg
      echo 40000 > $out/cpu-temperature
      sed -i "s|^sensor_type: temperature_host|&\nsensor_path: $out/cpu-temperature|" $out/sensors.cfg
    '';

  hostOnlyCfg = pkgs.callPackage ./host-only.nix { };
  setFiring = pkgs.writeText "set-firing.json" (
    builtins.toJSON {
      script = "SET_GCODE_VARIABLE MACRO=_KILN_STATE VARIABLE=state VALUE='\"firing\"'";
    }
  );
in
pkgs.testers.runNixOSTest {
  name = "kiln-host";

  nodes.kiln =
    { lib, options, ... }:
    {
      imports = [
        sops-nix.nixosModules.sops
        ../modules/base.nix
        ../modules/secrets.nix
        ../modules/wifi.nix
        ../modules/wifi-recovery.nix
        ../modules/netbird.nix
        ../modules/roles/kiln.nix
      ];
      networking.hostName = "kiln";
      services.udev.extraRules = ''SUBSYSTEM=="gpio", KERNEL=="gpiochip*", GROUP="gpio", MODE="0660"'';
      virtualisation.vlans = [
        1
        2
      ];
      networking.interfaces.eth2.ipv4.addresses = [
        {
          address = "100.64.0.1";
          prefixLength = 24;
        }
      ];
      kiln.web.interface = "eth2";
      kiln.klipperConfig = "${withFakeCpuTemperature options.kiln.klipperConfig.default}/printer.cfg";
      kiln.secretsFile = "${secrets}/kiln.yaml";
      sops.validateSopsFiles = false;
      # What the operator does to the card before first boot.
      system.activationScripts.plant-key.text = ''
        if ! [ -e /var/lib/sops-nix/host-key.txt ]; then
          mkdir -p /boot/firmware
          cp ${secrets}/key /boot/firmware/sops-host-key
        fi
      '';
      # The test driver switches the wireless module off in VMs.
      networking.wireless.enable = lib.mkOverride 0 true;
    };

  nodes.client = {
    virtualisation.vlans = [
      1
      2
    ];
    networking.interfaces.eth2.ipv4.addresses = [
      {
        address = "100.64.0.2";
        prefixLength = 24;
      }
    ];
  };

  testScript = ''
    start_all()
    client.wait_for_unit("multi-user.target")

    with subtest("services start without a network"):
        for unit in ["klipper-mcu", "klipper", "moonraker", "nginx", "netbird", "sshd"]:
            kiln.wait_for_unit(unit + ".service")
        kiln.fail("systemctl is-active network-online.target")
        kiln.wait_for_open_port(7125)

    with subtest("host MCU"):
        kiln.succeed("test -c $(readlink -f /tmp/klipper_host_mcu)")
        pid = kiln.succeed("systemctl show klipper-mcu -p MainPID --value").strip()
        kiln.succeed(f"chrt -p {pid} | grep SCHED_FIFO")
        kiln.wait_until_succeeds("grep -q 'Starting serial connect' /var/lib/kiln/logs/klippy.log", timeout=60)

    with subtest("host MCU and Klippy restart together"):
        before = kiln.succeed("systemctl show klipper -p MainPID --value")
        kiln.succeed("systemctl restart klipper-mcu")
        kiln.wait_for_unit("klipper.service")
        assert before != kiln.succeed("systemctl show klipper -p MainPID --value")

    with subtest("heat check cannot tell while Klippy looks for its boards"):
        status, out = kiln.execute("kiln-heat-check")
        assert status == 20, (status, out)
        kiln.succeed("systemctl start nix-gc.service")
        assert "exec-condition" in kiln.succeed("systemctl show nix-gc -p Result")

    with subtest("secrets"):
        kiln.wait_for_unit("sops-install-secrets.service")
        kiln.succeed("test -s /var/lib/sops-nix/host-key.txt")
        kiln.fail("test -e /boot/firmware/sops-host-key")
        conf = "/run/secrets/rendered/wpa_supplicant-networks.conf"
        kiln.succeed(f"grep -q 'ssid=\"example-home\"' {conf}")
        kiln.succeed(f"grep -q 'ssid=\"example-studio\"' {conf}")
        kiln.succeed(f"test $(stat -c %U:%a {conf}) = wpa_supplicant:400")
        kiln.wait_for_unit("wpa_supplicant.service")
        # NetBird's servers are out of reach, so it must still be trying.
        kiln.wait_until_succeeds("journalctl -u netbird -u netbird-enroll | grep -q 'failed creating connection to Management Service'", timeout=120)
        kiln.succeed("systemctl show netbird-enroll -p ActiveState --value | grep -E '^(active|activating)$'")
        kiln.fail("test -e /var/lib/netbird/enrolled")
        kiln.fail("journalctl -u netbird-enroll | grep -q -e 'unknown flag' -e not-a-real-key")

    with subtest("web page on NetBird only, SSH on both"):
        client.wait_until_succeeds("curl -sf -m 5 http://100.64.0.1/ | grep -qi mainsail", timeout=60)
        client.fail("curl -s -m 5 http://192.168.1.2/")
        client.fail("curl -s -m 5 http://192.168.2.2:7125/server/info")
        for ip in ["192.168.1.2", "100.64.0.1"]:
            client.succeed(f"nc -z -w 5 {ip} 22")

    with subtest("the firewall opens port 80 on NetBird's interface alone"):
        rules = kiln.succeed("iptables -S; ip6tables -S").splitlines()
        web = [r for r in rules if "--dport 80 " in r]
        assert len(web) == 2 and all("-i eth2 " in r for r in web), web

    with subtest("API through nginx"):
        client.wait_until_succeeds("curl -sf -m 5 http://100.64.0.1/server/info", timeout=60)
        # An address outside NetBird's range is refused by Moonraker as well.
        code = "curl -s -m 5 -o /dev/null -w '%{http_code}'"
        assert client.succeed(f"{code} http://192.168.2.2/server/info") == "401"
        assert client.succeed(f"{code} -H 'Origin: http://evil.example' http://100.64.0.1/server/info") == "403"
        assert client.succeed(f"{code} -H 'Origin: http://100.64.0.1' http://100.64.0.1/server/info") == "200"
        assert client.succeed(f"{code} --resolve kiln:80:100.64.0.1 http://kiln/server/info") == "200"
        client.fail("curl -s -m 5 --resolve evil.example:80:100.64.0.1 http://evil.example/")
        upgrade = "-H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGVzdHRlc3R0ZXN0dGVzdA=='"
        # curl keeps an accepted WebSocket open until its own timeout.
        for origin, want in [("http://100.64.0.1", "101"), ("http://evil.example", "403")]:
            got = client.succeed(f"{code} -m 3 {upgrade} -H 'Origin: {origin}' http://100.64.0.1/websocket || true")
            assert got == want, (origin, got)

    with subtest("heat check against real Klippy and Moonraker"):
        kiln.succeed("systemctl stop klipper && kiln-heat-check")
        kiln.succeed(
            "mkdir -p /run/systemd/system/klipper.service.d",
            "printf '[Service]\nExecStartPre=\nExecStart=\nExecStart=%s\n' "
            "'${klippy}/bin/klippy --api-server=/run/klipper/api -l /var/lib/kiln/logs/host-only.log ${hostOnlyCfg}'"
            " > /run/systemd/system/klipper.service.d/test.conf",
            "systemctl daemon-reload && systemctl start klipper",
        )
        kiln.wait_until_succeeds("kiln-heat-check", timeout=60)
        kiln.succeed("curl -sf --json @${setFiring} http://127.0.0.1:7125/printer/gcode/script")
        status, out = kiln.execute("kiln-heat-check")
        assert status == 10, (status, out)

    print(kiln.succeed("free -m; systemctl --failed --no-legend; ps -eo rss,comm --sort=-rss | head -12"))
  '';
}
