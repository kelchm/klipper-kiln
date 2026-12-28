// macOS shim: lets klippy/chelper/serialqueue.c compile. CAN is never used here.
#include <stdint.h>
struct can_frame { uint32_t can_id; uint8_t can_dlc, pad[3]; uint8_t data[8]; };
