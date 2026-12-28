#!/bin/sh
# Builds Klipper's C helper beforehand. Klippy does that itself on Linux, but its sources don't
# compile on macOS without the two small headers in shim/. A helper newer than them is used as is.
set -eu
helper="$KLIPPER_DIR/klippy/chelper"
shim="$PWD/sim/sil/shim"
if [ "$(uname)" = Darwin ]; then
  [ -z "$(find "$helper" \( -name '*.[ch]' -o -name '__init__.py' \) \
    -newer "$helper/c_helper.so" 2>&1)" ] && exit 0
  cd "$helper"
  # shellcheck disable=SC2046  # a list of files
  gcc -w -O2 -shared -fPIC -I "$shim" -o c_helper.so $(uv run --no-sync python -c '
import re
sources = open("__init__.py").read().split("DEST_LIB")[0]
print(*re.findall(r"\x27(\w+\.c)\x27", sources))')
else
  uv run --no-sync python -c '
import sys
sys.path.insert(0, sys.argv[1])
import chelper
chelper.get_ffi()' "$KLIPPER_DIR/klippy"
fi
