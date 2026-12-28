# kiln-heat-check against a fake Moonraker and systemctl.
{
  runCommand,
  callPackage,
  writeShellScriptBin,
  writeText,
  python3,
}:
let
  check = callPackage ../packages/kiln-heat-check.nix {
    systemd = writeShellScriptBin "systemctl" "cat unit-state";
    moonrakerUrl = "http://127.0.0.1:7125";
  };
  test = writeText "heat-check-test.py" ''
    import http.server, json, subprocess, threading

    OFF, ON, UNKNOWN = 0, 10, 20
    reply = {}

    class Moonraker(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            key = "info" if self.path == "/printer/info" else "status"
            body = reply[key]
            if body is None:
                self.send_error(503)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body.encode())
        def log_message(self, *args): pass

    server = http.server.HTTPServer(("127.0.0.1", 7125), Moonraker)

    def run(name, want, unit="active", klippy="ready", raw=None, info=None, **status):
        objects = {"gcode_macro _KILN_STATE": {}, "kiln": {},
                   "heater_generic kiln": {"target": 0.0, "power": 0.0},
                   "output_pin contactor_coil": {"value": 0.0}}
        if "macro" in status:
            objects["gcode_macro _KILN_STATE"] = {"state": status["macro"]}
        if "module" in status:
            objects["kiln"] = {"state": status["module"]}
        if "target" in status:
            objects["heater_generic kiln"]["target"] = status["target"]
        if "power" in status:
            objects["heater_generic kiln"]["power"] = status["power"]
        if "contactor" in status:
            objects["output_pin contactor_coil"]["value"] = status["contactor"]
        reply["info"] = info or (klippy and json.dumps({"result": {"state": klippy}}))
        reply["status"] = raw if raw is not None else json.dumps({"result": {"status": objects}})
        if status.get("no_status"):
            reply["status"] = None
        open("unit-state", "w").write(unit + "\n")
        got = subprocess.run(["kiln-heat-check"], capture_output=True, text=True)
        print(f"{name}: {got.returncode} {got.stdout.strip()}")
        assert got.returncode == want, (name, want, got)

    # Nothing is listening yet.
    run("moonraker down", UNKNOWN)
    run("klipper stopped", OFF, unit="inactive")
    run("klipper failed", OFF, unit="failed")
    run("klipper restarting", UNKNOWN, unit="activating")
    run("klipper unit missing", UNKNOWN, unit="")

    threading.Thread(target=server.serve_forever, daemon=True).start()
    run("klippy not connected", UNKNOWN, klippy=None)
    run("klippy starting", UNKNOWN, klippy="startup")
    run("klippy shutdown", OFF, klippy="shutdown")
    run("klippy error", OFF, klippy="error")
    run("info is not json", UNKNOWN, info="<html>")
    run("query fails", UNKNOWN, macro="idle", no_status=True)
    run("query is not json", UNKNOWN, raw="<html>")
    run("query is empty", UNKNOWN, raw="{}")
    run("no kiln state at all", UNKNOWN)
    for s in ["idle", "complete", "fault"]:
        run("macro " + s, OFF, macro=s)
    for s in ["firing", "holding"]:
        run("macro " + s, ON, macro=s)
    # The macros keep the contactor closed while cooling.
    run("macro cooling", ON, macro="cooling", contactor=1.0)
    run("macro unheard of", UNKNOWN, macro="melting")
    for s in ["idle", "cooling", "complete", "fault"]:
        run("module " + s, OFF, module=s)
    for s in ["ramp", "hold"]:
        run("module " + s, ON, module=s)
    run("module unheard of", UNKNOWN, module="paused")
    run("idle but heater set", ON, macro="idle", target=80.0)
    run("idle but heater powered", ON, macro="idle", power=0.2)
    run("idle but contactor closed", ON, macro="idle", contactor=1.0)
    run("macro idle, module ramp", ON, macro="idle", module="ramp")
  '';
in
runCommand "kiln-heat-check-test"
  {
    nativeBuildInputs = [
      python3
      check
    ];
  }
  ''
    python3 ${test} | tee $out
  ''
