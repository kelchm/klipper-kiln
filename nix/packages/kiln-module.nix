# The Python module from kiln/, as Klipper loads it: a folder for klippy/extras.
# With its licence, and that of the font whose glyphs are in panel/fonts.py.
{
  lib,
  runCommand,
  source, # the repo's kiln/ directory
  release, # shown on the panel and web page, and written in every record
}:
let
  files = lib.fileset.toSource {
    root = source;
    fileset = lib.fileset.fileFilter (f: f.hasExt "py") source;
  };
in
runCommand "kiln-module" { } ''
  cp -r ${files} $out
  chmod u+w $out
  cp ${../../LICENSE} $out/LICENSE
  cp ${../../tools/fonts/JetBrainsMono.LICENSE} $out/JetBrainsMono.LICENSE
  echo ${lib.escapeShellArg release} > $out/RELEASE
''
