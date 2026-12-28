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

    NOW = 5000.0
    # What each object reports with everything off.
    HEATER = {"target": 0.0, "power": 0.0}
    COIL = {"value": 0.0}
    MODULE = {"state": "idle", "contactor": False, "duty": 0, "tick_mono_s": NOW - 0.5}

    # `macro` is a state name; `module`, `heater` and `coil` are whole objects.
    def run(name, want, unit="active", klippy="ready", raw=None, info=None, no_status=False,
            now=NOW, macro=None, module={}, heater=HEATER, coil=COIL):
        objects = {"gcode_macro _KILN_STATE": {} if macro is None else {"state": macro},
                   "kiln": module, "heater_generic kiln": heater,
                   "output_pin contactor_coil": coil}
        reply["info"] = info or (klippy and json.dumps({"result": {"state": klippy}}))
        reply["status"] = raw if raw is not None else json.dumps({"result": {"eventtime": now, "status": objects}})
        if no_status:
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
    run("macro cooling", ON, macro="cooling", coil={"value": 1.0})
    run("macro unheard of", UNKNOWN, macro="melting")
    run("macro cooling, contactor open", OFF, macro="cooling")
    run("macro idle, heater set", ON, macro="idle", heater=HEATER | {"target": 80.0})
    run("macro idle, heater powered", ON, macro="idle", heater=HEATER | {"power": 0.2})
    run("macro idle, contactor closed", ON, macro="idle", coil={"value": 1.0})
    run("no kiln state, contactor closed", ON, coil={"value": 1.0})
    run("macro cooling, contactor missing", UNKNOWN, macro="cooling", coil={})
    run("macro idle, all outputs missing", UNKNOWN, macro="idle", heater={}, coil={})
    run("macro idle, target missing", UNKNOWN, macro="idle", heater={"power": 0.0})
    run("macro idle, power missing", UNKNOWN, macro="idle", heater={"target": 0.0})
    run("macro idle, contactor is text", UNKNOWN, macro="idle", coil={"value": "0"})
    run("macro idle, power is NaN", UNKNOWN, macro="idle", heater=HEATER | {"power": float("nan")})
    run("macro state is a number", UNKNOWN, macro=0)
    run("macro idle, no eventtime", UNKNOWN, macro="idle", now=None)
    run("macro firing, outputs missing", ON, macro="firing", heater={}, coil={})

    # The module needs neither of the macros' outputs.
    def module(name, want, change={}, without=None, **kw):
        status = {k: v for k, v in (MODULE | change).items() if k != without}
        run("module " + name, want, module=status, heater={}, coil={}, **kw)

    for s in ["idle", "cooling", "complete", "fault"]:
        module(s, OFF, {"state": s})
    for s in ["ramp", "hold"]:
        module(s, ON, {"state": s})
    module("unheard of", UNKNOWN, {"state": "paused"})
    module("cooling with power", ON, {"state": "cooling", "contactor": True, "duty": 0.5})
    module("idle, contactor closed", ON, {"contactor": True})
    module("idle, duty not 0", ON, {"duty": 0.5})
    for key in MODULE:
        module(f"without {key}", UNKNOWN, without=key)
        module(f"with {key} null", UNKNOWN, {key: None})
        module(f"with {key} as text", UNKNOWN, {key: "0"})
    module("tick 9 s old", OFF, {"tick_mono_s": NOW - 9})
    module("tick 11 s old", UNKNOWN, {"tick_mono_s": NOW - 11})
    module("tick from the future", UNKNOWN, {"tick_mono_s": NOW + 6})
    module("no eventtime", UNKNOWN, now=None)
    module("ramp with a stale tick", ON, {"state": "ramp", "tick_mono_s": 0})

    # Both present: either can say on, and off takes both.
    run("both idle", OFF, macro="idle", module=MODULE)
    run("macro idle, module ramp", ON, macro="idle", module=MODULE | {"state": "ramp"})
    run("macro firing, module idle", ON, macro="firing", module=MODULE)
    run("macro idle, module stale", UNKNOWN, macro="idle", module=MODULE | {"tick_mono_s": 0})
    run("module idle, macro without outputs", UNKNOWN, macro="idle", module=MODULE, heater={}, coil={})

    # A malformed object neither hides heat nor passes for an absent one.
    run("contactor closed, module is text", ON, module="bad", coil={"value": 1.0})
    run("macro firing, heater is text", ON, macro="firing", heater="bad")
    run("macro idle, module is false", UNKNOWN, macro="idle", module=False)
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
