// Shared simulated kiln. tests/process/bench.py has the same layout.
#include <stdint.h>
enum { TC_OK = 0, TC_FROZEN = 1, TC_OPEN = 2, TC_RESET = 3, TC_WIRE = 4 };
struct plant {
    volatile int32_t ssr, coil, ssr_changes, coil_changes;
    volatile int32_t tc_mode, ssr_welded, heatsink_adc, pad;
    volatile double temp, ambient, power, mass, loss;
    volatile double tc_last, tc_noise, tc_bias, t_last, mains_on_s;
    volatile double ssr_off_at, coil_open_at; // seconds, on the clock of now_s()
};
