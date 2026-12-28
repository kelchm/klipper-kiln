// macOS shim for newer klippy chelper
#include <stdint.h>
#define PR_SET_NAME 15
#define prctl(...) (0)
