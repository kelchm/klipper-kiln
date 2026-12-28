# The Python module from kiln/, as Klipper loads it: a folder for klippy/extras.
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
  echo ${lib.escapeShellArg release} > $out/RELEASE
''
