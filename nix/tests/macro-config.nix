# Loads the packaged macro config in the pinned Klippy, against the command sets
# of the real targets: the boards' STM32 firmware and the Linux host MCU.
# Klippy's batch mode simulates the MCUs, so this checks config and versions,
# not hardware.
{
  runCommand,
  callPackage,
  klipper,
  hostMcu,
  printerCfg,
}:
let
  boards = callPackage ../packages/klipper-mcu.nix {
    inherit klipper;
    kconfig = ../../firmware/stm32f042f6p6.kconfig;
  };
in
runCommand "kiln-macro-config-test" { passthru = { inherit boards; }; } ''
  printf '%s\n' 'KILN_VIEW VIEW=tech' 'KILN_MANUAL C=100' 'G4 P2000' 'KILN_MANUAL_OFF' > test.gcode
  ${klipper}/bin/klippy ${printerCfg} -i $PWD/test.gcode -o $PWD/moves -l $PWD/klippy.log \
    -d ${boards}/share/klipper/klipper.dict \
    -d host=${hostMcu}/share/klipper/klipper.dict \
    -d menu=${boards}/share/klipper/klipper.dict \
    || { cat klippy.log; exit 1; }
  # The log also quotes the whole config, so match only Klippy's own messages.
  if grep -E '^(Traceback|Config error|Unhandled exception|Unknown command|MCU error)' klippy.log; then exit 1; fi
  grep -E '^Loaded MCU' klippy.log | cut -c1-120 | tee $out
  [ "$(wc -l < $out)" -eq 3 ]
''
