# Where klipper-kiln goes next

*Status: direction agreed 2026-12-27, not started. "Tested" below means simulation or Klipper's own test harness. Nothing here has run on the kiln, the Pi or the boards yet.*

## Decision

**Stay on stock Klipper, pinned to one version. Replace the gcode macros with our own Python module, including the display and menu.** No fork, no standalone firmware.

What this rests on:
- The kiln is for one owner.
- A failure of the Pi, USB or display may end a firing, as long as the power goes off.
- The kiln has no real overheating hazard of its own. At 100 % it levels off where heat loss matches element power, as it could with its original mechanical controls. Software safeguards protect the load, make sure a firing ends, and look after the parts we added (SSR, heatsink, contactor, wiring).

## Why not the alternatives

- **Hard fork:** no requirement was found that needs one. A trial cut still loaded our config, but every kiln feature remained to be written, and upstream's tests were mostly lost.
- **Standalone firmware:** most of the work would rebuild the display, web UI, networking and updates. Its main gain, a firing that survives the Pi, is not needed.
- **Hardened macros:** the shared gcode lock can block the watchdog and abort, errors stop the runner silently, and testing is hard.

Most of the friction so far was the macro layer and our own design, not Klipper's core. Look at standalone firmware again only if Pi or Klipper failures keep costing firings.

## The module

**Two layers.** The firing logic is plain Python with no Klipper imports: time and temperature in, setpoint out. The Klipper layer calls it once a second, checks the reading, runs the fault checks, and sets the heater target and contactor together from the current state.

**Klipper keeps:** reading the thermocouple, switching the SSR, the LCD driver, encoder and buttons, LEDs, Moonraker and Mainsail.

**Programs** are separate files, checked when loaded or saved, and can be edited without a restart.

**Behaviour**
- The setpoint waits when the kiln falls more than about 15 °C behind. Hold time counts only at temperature.
- The module owns the contactor. The Expander opens it by itself if it is not refreshed for 5 s, so a dead Pi always cuts power. Today it can stay closed.
- The contactor opens if the kiln runs well above setpoint, the reading is missing, frozen or implausible, the program passes its maximum run time, the SSR heatsink overheats, or our own code fails. Faults stay latched until cleared.
- After a restart the kiln stays off and shows what was interrupted. No automatic resume. A program can be started from a chosen segment.
- Abort works from Mainsail and the front button even when another command is blocking.
- The MAX31856's open-thermocouple detection is turned on. Klipper leaves it off.
- `verify_heater` and `idle_timeout` are replaced by empty stand-ins, so they cannot end a firing.
- A kiln that is still hot shows "Cooling", not "Complete".

## The display

Klipper's LCD driver keeps a full 128×64 pixel buffer. The 16×4 text grid, 16×16 glyphs, Jinja templates and menu all come from the layer above it. We drop `[display]` and draw into the buffer ourselves. A probe module did this on unmodified v0.13.0 in Klipper's test harness.

- Text at any size and position, plus the schedule curve.
- One Python function per screen, and our own menu.
- Screens can be rendered to images on a laptop.
- This replaces the 1,490 lines of generated glyphs and the `[display_data]`, `[display_template]` and `[menu]` config.

Limit: after a full Klipper shutdown the display board ignores drawing commands, so the last screen stays up. Our own faults avoid a Klipper shutdown for this reason.

## Next

The full design, build order and known limits are in [design.md](design.md).

The repository is under the MIT licence, with the font and simulator exceptions listed in [README.md](../README.md#licence). As noted there, running `kiln/` inside stock Klipper makes a combined work under the GPLv3.
