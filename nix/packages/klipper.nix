# Klippy at the release the boards' firmware was built from. nixpkgs packages a
# later snapshot. Bump this only together with the firmware on both boards.
{
  klipper,
  fetchFromGitHub,
  lib,
}:
{
  # Files to add to klippy/extras, by name: { "kiln.py" = ./path; }
  extras ? { },
}:
klipper.overrideAttrs (old: rec {
  version = "0.13.0";
  src = fetchFromGitHub {
    owner = "Klipper3d";
    repo = "klipper";
    rev = "61c0c8d2ef40340781835dd53fb04cc7a454e37a"; # tag v0.13.0
    hash = "sha256-nctW2ZPvQlBJUKonGTFyXe797JnPMapGUI64ajYr0Oc=";
  };

  # nixpkgs copies a flashing tool from where newer releases keep it.
  installPhase =
    lib.replaceStrings [ "lib/katapult/flashtool.py" ] [ "lib/canboot/flash_can.py" ]
      old.installPhase;

  # Mark the version the way `git describe` does, so it matches the boards.
  postInstall = ''
    echo "v${version}-0-g${lib.substring 0 8 src.rev}" > $out/lib/klipper/.version
  ''
  + lib.concatStrings (
    lib.mapAttrsToList (name: file: ''
      cp -r ${file} $out/lib/klipper/extras/${name}
    '') extras
  );

  passthru = removeAttrs (old.passthru or { }) [ "updateScript" ];
})
