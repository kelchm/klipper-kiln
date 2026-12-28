#!/bin/sh
# Builds Klipper's own microcontroller code as an ordinary program, with board_sil.c as its board.
# Klipper's Makefile can't do this on macOS, which has no ELF objcopy to collect the commands from
# the object files. There, they go in a Mach-O section that segedit can read.
set -eu
src="$KLIPPER_DIR/src"
out="$PWD/.cache/sil"
here="$PWD/sim/sil"
# Nothing to do if it is newer than everything it is made from
if [ -x "$out/klipper_sil" ] &&
  [ -z "$(find "$here" "$src" -name '*.[ch]' -newer "$out/klipper_sil" | head -1)" ] &&
  [ "$here/build.sh" -ot "$out/klipper_sil" ]; then
  exit 0
fi
rm -rf "$out"
mkdir -p "$out/board-generic"
ln -s "$src/generic" "$out/board-generic/board"
cat > "$out/autoconf.h" <<C
#define CONFIG_CLOCK_FREQ 20000000
#define CONFIG_MACH_SIMU 1
#define CONFIG_MACH_AVR 0
#define CONFIG_INLINE_STEPPER_HACK 0
#define CONFIG_HAVE_STRICT_TIMING 0
#define CONFIG_WANT_SOFTWARE_SPI 0
#define CONFIG_HAVE_LIMITED_CODE_SIZE 0
#define CONFIG_HAVE_GPIO 1
#define CONFIG_HAVE_BOOTLOADER_REQUEST 0
#define CONFIG_SERIAL_BAUD 250000
C
# An ordinary program can't always be on time to 1 ms. Klipper's own Linux MCU allows 100 ms too
sed 's/timer_from_us(1000))/timer_from_us(100000))/' "$src/generic/timer_irq.c" > "$out/timer_irq.c"

darwin=''
[ "$(uname)" = Darwin ] && darwin=yes
build() {
  if [ "$darwin" ]; then
    gcc -w -std=gnu11 -O2 -iquote "$out" -iquote "$src" -iquote "$out/board-generic" \
      '-D__section(S)=__attribute__((section("__DATA,__ctr")))' "$@"
  else
    gcc -w -std=gnu11 -O2 -iquote "$out" -iquote "$src" -iquote "$out/board-generic" "$@"
  fi
}
for file in "$src/sched.c" "$src/command.c" "$src/basecmd.c" "$src/gpiocmds.c" \
  "$src/adccmds.c" "$src/spicmds.c" "$src/thermocouple.c" \
  "$src/generic/crc16_ccitt.c" "$src/generic/alloc.c" \
  "$out/timer_irq.c" "$here/board_sil.c"; do
  object="$out/$(basename "$file" .c).o"
  build -c "$file" -o "$object"
  if [ "$darwin" ]; then
    segedit "$object" -extract __DATA __ctr "$object.ctr" 2>/dev/null || : > "$object.ctr"
  else
    objcopy -j .compile_time_request -O binary "$object" "$object.ctr"
  fi
done
cat "$out"/*.ctr | tr -s '\0' '\n' > "$out/ctr.txt"
(cd "$KLIPPER_DIR" && python3 scripts/buildcommands.py \
  -d "$out/klipper.dict" -t 'gcc;as;ld;;;' "$out/ctr.txt" "$out/ctr.c")
gcc -w -std=gnu11 -O2 -iquote "$out" -iquote "$src" -iquote "$out/board-generic" \
  -c "$out/ctr.c" -o "$out/ctr.o"
gcc "$out"/*.o -lm -o "$out/klipper_sil"
echo "Built $out/klipper_sil"
