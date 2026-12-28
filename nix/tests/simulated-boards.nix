# Klipper's own microcontroller code as an ordinary program with a small simulated
# kiln, from sim/sil/. tests/process/ uses the same one. It has the Expander's and
# the Pi's pins, but not the panel's.
{
  stdenv,
  python3,
  klipper,
}:
stdenv.mkDerivation {
  pname = "kiln-simulated-boards";
  inherit (klipper) version;
  src = ../../sim/sil;
  nativeBuildInputs = [ python3 ];
  dontUnpack = true;
  buildPhase = ''
    mkdir -p sim
    cp -r $src sim/sil
    KLIPPER_DIR=${klipper.src} sh sim/sil/build.sh
  '';
  installPhase = "install -D -m 0555 .cache/sil/klipper_sil $out/bin/klipper-sil";
}
