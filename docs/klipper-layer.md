# The module in Klipper, the simulator and their tests

*Nothing here has run on the Pi, the boards or the kiln. "Tested" means Klipper's real host code with simulated boards, or its compiled microcontroller code on a computer. Behaviour: [design.md](design.md). Names and texts: [contract.md](contract.md).*

## Try it

```
mise run sim                        # then open http://127.0.0.1:7190/
mise run sim -- --speed 100 --fresh # as fast as it goes, starting with nothing
mise run sim -- --help
```

The page has the front panel on the left and the real web page on the right, both on the same simulated kiln. Arrow keys turn the knob, Space presses or holds it, Esc is the front stop button. Any of them drops the speed to 1× for 10 s. It keeps its programs, records and `klippy.log` in `.cache/sim/`.

Scripts can use the same things under `/sim/api/`. The calls are listed at `Handler` in [`sim/kilnsim.py`](../sim/kilnsim.py):

```
curl -X POST localhost:7190/sim/api/command -d '{"name": "start", "params": {"program": "bisque_06"}}'
curl -X POST localhost:7190/sim/api/break -d '{"thermocouple": "open"}'
curl -X POST localhost:7190/sim/api/kill -d '{"ssr": "off"}'
curl localhost:7190/sim/api/state
```

Use it to judge behaviour and screens, not finish times: nothing above 872 °C has been measured.

## Tests

| Command | What runs |
|---|---|
| `mise run klipper` | Fetches Klipper v0.13.0, links the module into it and builds its C helper. Needed once |
| `mise run check` | Everything except the process tests. Those that need Klipper are skipped without it, except in CI |
| `mise run test-klippy` | Klipper's host code in simulated time: full firings, faults, restarts, every contract command, the panel, the simulator |
| `mise run test-process` | Ten scenarios with a real klippy process and Klipper's compiled microcontroller code, in real time |
| `mise run soak` | Random firings, faults and kills for as long as you like. Not part of `check`. See below |

Simulated time leaves out Klipper's serial code and the real firmware. The process tests are there for those.

### Soak

```sh
mise run soak -- --minutes 180 --workers 2            # both phases, equal time for each
mise run soak -- --phase core --seeds 1000..1099      # these seeds, however long they take
mise run soak -- --phase klippy --seed 8              # one again, with everything that happened
```

A seed is one scenario and always the same one, so every failure comes with the command that repeats it. It stays the same only until [`sim/soak/`](../sim/soak/) or what it tests changes. `core` runs the firing core and the recorder with the simulated kiln. `klippy` runs the whole module in Klipper's host code and kills it with the SSR on, off, or with a fault not cleared.

`--minutes` and `--duration` say when the last scenario may start. One that is still running 30 s after that, or 330 s after its own start, is killed from outside and counts as a failure, so a run always ends.

`klippy` checks the whole status against the contract each time it is published. `core` does so whenever the state, segment, fault, actions or an event changes, and once a simulated minute: every second would take twice as long. What may never happen, such as heat outside a firing, is checked every second in both.

Any fault needs a cause: either something the scenario broke, or one of the known trips with nothing broken, which the summary counts separately and which don't fail a run. `run_time` also has to come at the firing's limit. Those are `_known` in [`sim/soak/shared.py`](../sim/soak/shared.py).

## Config

`kiln/` is linked or copied to `klippy/extras/kiln`. Klipper's own files don't change. [`sim/sim.cfg`](../sim/sim.cfg) is a complete example.

| `[kiln]` option | Meaning |
|---|---|
| `contactor_pin` | Output for the contactor coil |
| `heatsink_sensor` | The `[temperature_sensor ...]` on the SSR heatsink |
| `programs_path`, `records_path` | Folders |
| `fault_path` | A file for the fault that has not been cleared yet |
| `recover_delay` | Seconds from a Klipper shutdown until it restarts itself. 10 if left out |

- **`[kiln]` must be the first section.** It puts stand-ins in place of `verify_heater`, `idle_timeout`, `pid_calibrate` and `print_stats` before Klipper loads its own. Don't add sections with those names.
- `[heater_generic kiln]` needs `sensor_type: KILN_MAX31856`, which also takes Klipper's `tc_type`, `tc_averaging_count` and `tc_use_50Hz_filter`.
- `[kiln_panel]` is optional. It needs `[neopixel fysetc_mini12864]` and replaces `[display]`.
- A file `kiln/RELEASE`, written when the system is built, gives the version shown as `release`.

## When Klipper stops

| What happens | Then |
|---|---|
| klippy dies | The Expander opens the contactor within 5 s, whether the SSR was on or off |
| Shutdown or emergency stop | Everything is off at once. It restarts itself after `recover_delay` |
| A board can't be reached | It tries again at once three times, then after 10, 30 and 60 s, then every minute |
| `RESTART`, `FIRMWARE_RESTART` | Heat goes off, the contactor opens once the SSR has been off for a second, the record is closed, then it restarts |

The kiln is always off afterwards.

If readings stop arriving altogether, rather than being bad, Klipper no longer refreshes the SSR and the Expander usually shuts down before our own 5 s are over. The contactor then opens sooner, and the firing shows as interrupted instead of as a fault.
