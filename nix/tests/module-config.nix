# Loads the packaged module config in the pinned Klippy, with the module, against
# the command sets of the real boards. As in macro-config.nix, the boards are
# simulated, so this checks config and versions, not hardware. Then compares the
# hardware sections with the macros' config and with the simulator's.
{
  runCommand,
  writeText,
  python3,
  klipper,
  boards, # built with the boards' own kconfig
  hostMcu,
  printerCfg,
}:
let
  compare = writeText "compare-configs.py" ''
    import configparser, pathlib, sys

    def read(*paths):
        config = configparser.RawConfigParser(strict=False, inline_comment_prefixes=("#", ";"))
        for path in paths:
            config.read_string(pathlib.Path(path).read_text(), path)
        return {name: dict(config[name]) for name in config.sections()}

    module, sim, macros = read(sys.argv[1]), read(sys.argv[2]), read(*sys.argv[3:])
    text = pathlib.Path(sys.argv[1]).read_text()
    assert next(l for l in text.splitlines() if l.startswith("[")) == "[kiln]"
    gone = {"verify_heater kiln", "idle_timeout", "pid_calibrate", "print_stats", "display"}
    assert not gone & set(module), gone & set(module)
    assert not [name for name in module if name.startswith(("gcode_macro", "menu", "include"))]

    # The same boards, pins and settings as the macros, apart from the sensor type.
    for name in ["mcu", "mcu host", "mcu menu", "printer"]:
        assert module[name] == macros[name], name
    # Limits included: Klipper shuts down when one of these leaves its range.
    sensors = {f"temperature_sensor {n}" for n in ["ssr_heatsink", "pi_cpu", "mcu_expander", "mcu_menu"]}
    for config in (module, macros):
        assert {name for name in config if name.startswith("temperature_sensor ")} == sensors
    for name in sensors:
        assert {"min_temp", "max_temp"} <= set(macros[name]), name
        assert module[name] == macros[name], name
    heater = macros["heater_generic kiln"] | {"sensor_type": "KILN_MAX31856"}
    assert module["heater_generic kiln"] == heater
    assert module["kiln"]["contactor_pin"] == macros["output_pin contactor_coil"]["pin"]
    for option, value in module["kiln_panel"].items():
        assert macros["display"][option] == value, option
    leds = "neopixel fysetc_mini12864"
    for option in ["pin", "chain_count", "color_order"]:
        assert module[leds][option] == macros[leds][option], option

    # The simulator's config is what the module's own tests run with. Nothing in
    # it may be missing or different here, except where its boards and files are.
    for name, options in sim.items():
        for option, value in options.items():
            if option != "serial" and not option.endswith("_path"):
                assert module[name][option] == value, (name, option)
        assert set(options) <= set(module[name]), name
    print("the hardware matches config/ and sim/sim.cfg")
  '';
in
runCommand "kiln-module-config-test" { nativeBuildInputs = [ python3 ]; } ''
  python3 ${compare} ${printerCfg} ${../../sim/sim.cfg} \
    ${../../config/kiln.cfg} ${../../config/sensors.cfg} \
    ${../../config/outputs.cfg} ${../../config/display.cfg} | tee $out

  mkdir -p data/{programs,records,gcodes}
  sed "s|/var/lib/kiln|$PWD/data|" ${printerCfg} > printer.cfg
  printf '%s\n' 'G4 P5000' 'KILN_ABORT' 'G4 P2000' > test.gcode
  ${klipper}/bin/klippy $PWD/printer.cfg -i $PWD/test.gcode -o $PWD/moves -l $PWD/klippy.log \
    -d ${boards}/share/klipper/klipper.dict \
    -d host=${hostMcu}/share/klipper/klipper.dict \
    -d menu=${boards}/share/klipper/klipper.dict \
    || { cat klippy.log; exit 1; }
  if grep -E '^(Traceback|Config error|Unhandled exception|Unknown command|MCU error)' klippy.log; then
    cat klippy.log
    exit 1
  fi
  grep -E '^Loaded MCU' klippy.log | cut -c1-120 | tee loaded
  [ "$(wc -l < loaded)" -eq 3 ]
  cat loaded >> $out
''
