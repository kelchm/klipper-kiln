# The Python module on the kiln role, in a VM with two networks: eth1 stands in
# for the kiln's WiFi, eth2 for NetBird. It boots with the macros and then moves
# to the module, as the kiln will. First with the config as it ships, a stand-in for
# the Pi's temperature and no USB boards. Then with simulated boards, without the
# panel, so that Klippy is ready.
{ pkgs, klipper }:
let
  boards = pkgs.callPackage ./simulated-boards.nix { inherit klipper; };
  stateDir = "/var/lib/kiln";
  release = "vm-test";
  # Fields as in sim/sil/kiln_plant.h, values as in tests/process/bench.py.
  newKiln = pkgs.writers.writePython3 "new-kiln" { } ''
    import struct
    import sys

    whole = [0, 0, 0, 0, 0, 0, 3911, 0]
    real = [25.0, 25.0, 3550.0, 400.0, 12.0, 0.0, 0.06, 0.0, 0.0, 0.0, 0.0, 0.0]
    with open(sys.argv[1], "wb") as f:
        f.write(struct.pack("8i12d", *whole, *real))
  '';
  # What PID_CALIBRATE and SAVE_CONFIG leave behind with the macros.
  savedPid = pkgs.writeText "saved-pid" ''

    #*# <---------------------- SAVE_CONFIG ---------------------->
    #*# DO NOT EDIT THIS BLOCK OR BELOW. The contents are auto-generated.
    #*#
    #*# [heater_generic kiln]
    #*# control = pid
    #*# pid_kp = 1
    #*# pid_ki = 1
    #*# pid_kd = 1
  '';
  # VMs have no CPU temperature, which the config reads.
  withFakeCpuTemperature =
    printerCfg:
    pkgs.runCommand "kiln-module-config-vm" { } ''
      sed 's|^sensor_type: temperature_host$|&\nsensor_path: ${pkgs.writeText "cpu-temperature" "40000\n"}|' \
        ${printerCfg} > $out
      grep -q ^sensor_path: $out
    '';
  # The simulated Expander is no STM32, so it has no chip temperature either.
  withoutPanel =
    printerCfg:
    pkgs.runCommand "kiln-module-config-no-panel" { } ''
      awk '/^\[/ { drop = /^\[(mcu menu|kiln_panel|neopixel .*|temperature_sensor mcu_.*)\]/ } !drop' \
        ${printerCfg} > $out
      if grep menu $out; then exit 1; fi
    '';
in
pkgs.testers.runNixOSTest {
  name = "kiln-module";

  nodes.kiln =
    { lib, ... }:
    {
      imports = [ ../modules/roles/kiln.nix ];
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
      kiln.release = release;

      specialisation.module.configuration =
        { options, ... }:
        {
          kiln.controller = "module";
          kiln.klipperConfig = withFakeCpuTemperature options.kiln.klipperConfig.default;
        };
      specialisation.boards.configuration =
        { config, options, ... }:
        {
          kiln.controller = "module";
          kiln.klipperConfig = withoutPanel (withFakeCpuTemperature options.kiln.klipperConfig.default);
          # Where the real Expander appears.
          systemd.services.expander = {
            wantedBy = [ "klipper-mcu.service" ];
            before = [ "klipper-mcu.service" ];
            serviceConfig = {
              User = "klipper";
              RuntimeDirectory = "kiln-boards";
              ExecStartPre = [
                "+${pkgs.coreutils}/bin/install -d -o klipper /dev/serial /dev/serial/by-id"
                "${newKiln} /run/kiln-boards/kiln"
              ];
              ExecStart = "${boards}/bin/klipper-sil /dev/serial/by-id/usb-Klipper_stm32f042x6_240005000143534133343520-if00 /run/kiln-boards/kiln 1";
            };
          };
          systemd.services.klipper-mcu.serviceConfig.ExecStart =
            lib.mkForce "${boards}/bin/klipper-sil /tmp/klipper_host_mcu /run/kiln-boards/kiln 0";
        };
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
    import json

    LOG = "${stateDir}/logs/klippy.log"
    PROGRAMS = "${stateDir}/programs"
    WEB = "http://100.64.0.1"
    UNITS = ["klipper-mcu", "klipper", "moonraker", "nginx"]
    base = ""

    def switch(name):
        kiln.succeed(f"{base}/specialisation/{name}/bin/switch-to-configuration test")
        for unit in UNITS:
            kiln.wait_for_unit(unit + ".service")

    def api(path, body=None):
        send = "" if body is None else f"--json '{json.dumps(body)}'"
        return json.loads(kiln.succeed(f"curl -sf -m 10 {send} 'http://127.0.0.1:7125{path}'"))["result"]

    def status():
        return api("/printer/objects/query?kiln")["status"]["kiln"]

    def heat():
        code, out = kiln.execute("kiln-heat-check")
        print(out)
        return code

    def headers(path, *options):
        return client.succeed(f"curl -s -m 5 -D - -o /dev/null {' '.join(options)} {WEB}{path}").lower()

    def no_errors():
        # The log also quotes the whole config, so match only Klippy's own messages.
        kiln.fail(f"grep -E '^(Traceback|Config error|Unhandled exception|Unknown command)|ImportError' {LOG}")

    start_all()
    client.wait_for_unit("multi-user.target")
    for unit in UNITS:
        kiln.wait_for_unit(unit + ".service")
    base = kiln.succeed("readlink -f /run/current-system").strip()

    with subtest("the macros have none of this"):
        kiln.fail(f"test -e {PROGRAMS}")
        kiln.fail("systemctl cat kiln-starter-programs")
        client.wait_until_succeeds(f"curl -sf -m 5 {WEB}/ | grep -qi mainsail", timeout=60)
        client.fail(f"curl -s -m 5 {WEB}/kiln/ | grep -q 'Kiln · Now'")

    with subtest("move from the macros to the module, with nothing plugged in"):
        kiln.succeed("cat ${savedPid} >> ${stateDir}/config/printer.cfg")
        kiln.succeed(f"rm -f {LOG}")
        switch("module")
        kiln.wait_until_succeeds("curl -sf http://127.0.0.1:7125/printer/objects/list | grep -q '\"kiln\"'", timeout=30)
        objects = set(api("/printer/objects/list")["objects"])
        assert {"kiln", "print_stats", "idle_timeout", "heater_generic kiln"} <= objects, objects
        no_errors()
        kiln.succeed("grep -q 'SAVE_CONFIG' ${stateDir}/config/printer.cfg")
        settings = api("/printer/objects/query?configfile")["status"]["configfile"]["settings"]
        assert settings["heater_generic kiln"]["control"] == "watermark", settings
        guards = {"pi_cpu": (0, 90), "mcu_expander": (0, 100), "mcu_menu": (0, 100), "ssr_heatsink": (-20, 150)}
        for name, limits in guards.items():
            sensor = settings[f"temperature_sensor {name}"]
            assert (sensor["min_temp"], sensor["max_temp"]) == limits, sensor
        # What was read from the config, defaults included. The panel has no status
        # to list, and Klipper's own guards would show up here if they had loaded.
        assert settings["kiln_panel"]["cs_pin"] == "menu:PA4", settings
        assert not {"verify_heater kiln", "idle_timeout", "pid_calibrate"} & set(settings), settings
        assert heat() == 20
        kiln.fail("systemctl is-active network-online.target")

    with subtest("starter programs"):
        assert kiln.succeed(f"ls {PROGRAMS}").split() == [
            "bisque_06.json", "glaze_5_bright.json", "glaze_6_durable.json", "glaze_6_slow_cool.json"
        ]
        kiln.succeed(f"test $(stat -c %U:%a {PROGRAMS}/bisque_06.json) = klipper:644")
        # The owner edits one, deletes one and loses one.
        kiln.succeed(
            f"echo edited > {PROGRAMS}/bisque_06.json",
            f"mv {PROGRAMS}/glaze_5_bright.json {PROGRAMS}/glaze_5_bright.json.deleted",
            f"rm {PROGRAMS}/glaze_6_durable.json",
            f"touch {PROGRAMS}/.starter.old",  # from a power cut
            "systemctl restart klipper",
        )
        kiln.wait_until_succeeds(f"test -e {PROGRAMS}/glaze_6_durable.json", timeout=30)
        kiln.wait_until_fails("systemctl is-active kiln-starter-programs", timeout=30)
        assert kiln.succeed(f"cat {PROGRAMS}/bisque_06.json") == "edited\n"
        kiln.fail(f"test -e {PROGRAMS}/glaze_5_bright.json")
        kiln.fail(f"ls -A {PROGRAMS} | grep starter")
        kiln.succeed(f"rm {PROGRAMS}/*")

    with subtest("with boards, Klippy is ready"):
        kiln.succeed(f"rm -f {LOG}")
        switch("boards")
        kiln.wait_until_succeeds("curl -sf http://127.0.0.1:7125/printer/info | grep -q '\"state\": *\"ready\"'", timeout=90)
        kiln.wait_until_succeeds("curl -sf 'http://127.0.0.1:7125/printer/objects/query?kiln' | grep -q '\"valid\": *true'", timeout=30)
        found = status()
        assert (found["state"], found["release"], found["fault"]) == ("idle", "${release}", None), found
        assert heat() == 0
        assert api("/printer/objects/query?temperature_sensor%20pi_cpu")["status"]["temperature_sensor pi_cpu"]["temperature"] == 40
        listed = api("/printer/kiln/programs", {})
        assert listed["ok"] and len(listed["programs"]) == 4 and not listed["bad"], listed

    with subtest("Mainsail can edit the programs"):
        files = [f["path"] for f in api("/server/files/list?root=config")]
        assert "programs/bisque_06.json" in files, files
        kiln.succeed(
            f"cp {PROGRAMS}/bisque_06.json /tmp/mine.json && sed -i s/bisque_06/mine/ /tmp/mine.json",
            "curl -sf -F root=config -F path=programs -F file=@/tmp/mine.json http://127.0.0.1:7125/server/files/upload",
            f"test -f {PROGRAMS}/mine.json",
        )
        assert len(api("/printer/kiln/programs", {})["programs"]) == 5

    with subtest("heat on, then off"):
        reply = api("/printer/kiln/manual", {"target_c": 300})
        assert reply["ok"], reply
        assert heat() == 10
        kiln.succeed("systemctl start nix-gc.service")
        kiln.succeed("journalctl -u nix-gc | grep \"Skipped due to 'exec-condition'\"")
        assert api("/printer/objects/query?print_stats")["status"]["print_stats"]["state"] == "printing"
        kiln.wait_until_succeeds(
            "curl -sf 'http://127.0.0.1:7125/printer/objects/query?kiln' | ${pkgs.jq}/bin/jq -e '.result.status.kiln.temp_c > 60'",
            timeout=30,
        )
        assert api("/printer/kiln/abort", {})["ok"]
        kiln.wait_until_succeeds("kiln-heat-check", timeout=15)
        found = status()
        assert (found["outcome"], found["contactor"], found["duty"]) == ("aborted", False, 0), found
        no_errors()

    with subtest("web page"):
        assert "location: http://100.64.0.1/kiln/\r" in headers("/kiln")
        client.succeed(f"curl -sf -m 5 {WEB}/kiln/ | grep -q 'Kiln · Now'")
        for path in ["/kiln/", "/kiln/index.html"]:
            assert "cache-control: no-store\r" in headers(path)
        script = headers("/kiln/app.js")
        assert " 200 " in script and "javascript" in script and "cache-control: no-cache\r" in script, script
        etag = script.split("etag: ")[1].split("\r")[0]
        assert "kiln-web" not in etag and len(etag) > 32, etag  # the store path's hash
        assert " 304 " in headers("/kiln/app.js", f"-H 'If-None-Match: {etag}'")
        assert " 404 " in headers("/kiln/nothing.js")
        # Mainsail and Moonraker are where they were.
        client.succeed(f"curl -sf -m 5 {WEB}/ | grep -qi mainsail", f"curl -sf -m 5 {WEB}/server/info")

    with subtest("records, also with Klipper and Moonraker stopped"):
        kiln.succeed("systemctl stop klipper moonraker")
        assert heat() == 0
        records = json.loads(client.succeed(f"curl -sf -m 5 {WEB}/kiln/records/index.json"))["records"]
        assert [(r["id"], r["name"]) for r in records] == [(1, "Manual")], records
        lines = client.succeed(f"curl -sf -m 5 --compressed {WEB}/kiln/records/0001.jsonl").splitlines()
        assert json.loads(lines[0])["info"]["release"] == "${release}", lines[0]
        found = headers("/kiln/records/0001.jsonl", "--compressed")
        for want in ["cache-control: no-cache", "content-encoding: gzip", "application/jsonl"]:
            assert want in found, found
        assert "cache-control: no-cache" in headers("/kiln/records/0001.notes.json")
        for method in ["PUT", "POST", "DELETE"]:
            assert " 405 " in headers("/kiln/records/0001.jsonl", f"-X {method}")
        assert " 403 " in headers("/kiln/records/")  # no listing
        kiln.succeed("test $(stat -c %U:%G:%a ${stateDir}/records) = klipper:nginx:2750")

    with subtest("NetBird only"):
        for path in ["/", "/kiln/", "/kiln/records/index.json"]:
            client.succeed(f"curl -sf -m 5 -o /dev/null {WEB}{path}")
            client.fail(f"curl -s -m 5 http://192.168.1.2{path}")
        rules = kiln.succeed("iptables -S; ip6tables -S").splitlines()
        web = [r for r in rules if "--dport 80 " in r]
        assert len(web) == 2 and all("-i eth2 " in r for r in web), web

    with subtest("back to the macros"):
        kiln.succeed(f"{base}/bin/switch-to-configuration test")
        kiln.succeed("grep -q 'gcode_macro' ${stateDir}/config/printer.cfg || grep -q 'include /nix/store' ${stateDir}/config/printer.cfg")
        kiln.succeed(f"test -e {PROGRAMS}/mine.json")  # the owner's files stay

    print(kiln.succeed("free -m; systemctl --failed --no-legend"))
  '';
}
