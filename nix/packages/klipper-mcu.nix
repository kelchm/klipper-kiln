# Klipper's micro-controller code, from the same source as Klippy. Built for
# "linux" it is the Pi's own MCU, a process that owns SPI. `firmware` takes a
# board's kconfig; the tests use it to load the config against the real boards'
# command set.
{
  stdenv,
  lib,
  python3,
  klipper,
  gcc-arm-embedded,
  kconfig ? null,
}:
let
  isLinux = kconfig == null;
in
stdenv.mkDerivation {
  pname = if isLinux then "klipper-mcu" else "klipper-board-firmware";
  inherit (klipper) version src;

  nativeBuildInputs = [ python3 ] ++ lib.optional (!isLinux) gcc-arm-embedded;

  postPatch = ''
    patchShebangs scripts
    # Without git the build stamps the time and host name into the binary.
    substituteInPlace scripts/buildcommands.py \
      --replace-fail 'version = git_version()' 'version = "v${klipper.version}-0-g${
        lib.substring 0 8 klipper.src.rev
      }"'
  '';

  configurePhase = ''
    runHook preConfigure
    ${
      if isLinux then "echo CONFIG_MACH_LINUX=y > .config" else "cp ${kconfig} .config; chmod u+w .config"
    }
    make olddefconfig
    ${lib.optionalString isLinux "grep -qx CONFIG_MACH_LINUX=y .config"}
    runHook postConfigure
  '';

  enableParallelBuilding = true;

  installPhase = ''
    runHook preInstall
    install -D -m 0444 out/klipper.dict $out/share/klipper/klipper.dict
    ${
      if isLinux then
        "install -D -m 0555 out/klipper.elf $out/bin/klipper-mcu"
      else
        "install -D -m 0444 out/klipper.bin $out/share/klipper/klipper.bin"
    }
    runHook postInstall
  '';
  dontFixup = !isLinux;

  meta = {
    description = "Klipper micro-controller code";
    license = lib.licenses.gpl3Only;
    platforms = lib.platforms.linux;
  }
  // lib.optionalAttrs isLinux { mainProgram = "klipper-mcu"; };
}
