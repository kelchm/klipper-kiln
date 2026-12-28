# Today's macro config from config/, as one store path with absolute includes.
# config/network.cfg is never read: it names a private WiFi network, and it
# drives the old Raspberry Pi OS install's nmcli.
{
  lib,
  runCommand,
  source, # the repo's config/ directory
  gcodesDir,
}:
let
  files = lib.fileset.toSource {
    root = source;
    fileset = lib.fileset.difference (lib.fileset.fileFilter (f: f.hasExt "cfg") source) (
      source + "/network.cfg"
    );
  };
in
runCommand "kiln-macro-config" { } ''
  cp -r ${files} $out
  chmod -R u+w $out

  substituteInPlace $out/kiln.cfg \
    --replace-fail '[include network.cfg]' "" \
    --replace-fail 'path: ~/kiln_data/gcodes' 'path: ${gcodesDir}'
  # Klippy runs a copy of kiln.cfg elsewhere, so relative includes would miss.
  sed -i "s|^\[include |[include $out/|" $out/kiln.cfg
  mv $out/kiln.cfg $out/printer.cfg

  # The WiFi Mode menu calls macros that only network.cfg defines.
  awk '/^\[/ { drop = /^\[menu __main __wifi[] ]/ } !drop' $out/display-menu.cfg > menu
  mv menu $out/display-menu.cfg

  if grep -rniE 'network\.cfg|gcode_shell_command|RUN_SHELL_COMMAND|WIFI_' $out; then
    echo "the config still refers to network.cfg" >&2
    exit 1
  fi
''
