# The web page has no login, and only the firewall keeps it off the kiln's WiFi.
# Reads the rules the real host will load, then checks that the role refuses to
# build with port 80 open anywhere else. vm.nix tries it with real traffic.
{
  lib,
  runCommand,
  python3,
  writeText,
  kiln,
}:
let
  # True if the host refuses to build with these firewall settings.
  refused =
    firewall:
    lib.any (a: !a.assertion && lib.hasInfix "Open port 80" a.message)
      (kiln.extendModules { modules = [ { networking = { inherit firewall; }; } ]; }).config.assertions;
  range = [
    {
      from = 1;
      to = 1024;
    }
  ];
  cases = {
    "as it is" = !refused { };
    "off" = refused { enable = lib.mkForce false; };
    "every interface" = refused { allowedTCPPorts = [ 80 ]; };
    "every interface, in a range" = refused { allowedTCPPortRanges = range; };
    "WiFi" = refused { interfaces.wlan0.allowedTCPPorts = [ 80 ]; };
    "WiFi, in a range" = refused { interfaces.wlan0.allowedTCPPortRanges = range; };
    "WiFi trusted" = refused { trustedInterfaces = [ "wlan0" ]; };
    "not on wt0" = refused { interfaces.wt0.allowedTCPPorts = lib.mkForce [ ]; };
  };
  wrong = lib.attrNames (lib.filterAttrs (_: ok: !ok) cases);

  test = writeText "firewall-test.py" ''
    import re, sys

    web = []
    for line in open(sys.argv[1]):
        if "nixos-fw-accept" not in line or not re.search(r"-A nixos-fw\b", line):
            continue
        interface = re.search(r"-i (\S+)", line)
        ports = re.search(r"--dport (\d+)(?::(\d+))?", line)
        udp = "-p udp" in line
        if ports:
            first, last = int(ports[1]), int(ports[2] or ports[1])
            if not udp and first <= 80 <= last:
                web.append(interface and interface[1])
        elif interface:
            assert interface[1] == "lo", "accepts everything: " + line
    print("port 80 is open on", web)
    assert web == ["wt0"], web
  '';
in
assert lib.assertMsg (wrong == [ ]) "firewall cases with the wrong result: ${toString wrong}";
runCommand "kiln-firewall-test" { nativeBuildInputs = [ python3 ]; } ''
  start=${lib.escapeShellArg kiln.config.systemd.services.firewall.serviceConfig.ExecStart}
  start=''${start#@}
  python3 ${test} "''${start%% *}" | tee $out
''
