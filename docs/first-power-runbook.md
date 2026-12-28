# Bench test · element disconnected

**Unplug the kiln, disconnect the heating element, and insulate its leads before starting.**
Verify power is off before touching wiring. Keep the element isolated throughout.

Date __________________  Software release __________________  Operator __________________

The new controller has not yet run on the real boards or kiln. These are expected results.
**Do not reconnect the element until tests 4, 6 (both trials) and 10 pass.**

Power only the bench controls. Use a **manual hold at 100 °C (212 °F)** unless stated.
“Heating” means a heat command. Watch the SSR indicator and time the actual contactor
from each action until it opens. Restore connections, clear faults and start a fresh hold as needed.

| # | Pass | What to do | What to expect | Result / Notes |
|---|---|---|---|---|
| 1 | [ ] | Power on. Then warm the thermocouple (TC) tip by hand. | Panel ready unaided. Reading within 3 °C of room temperature, then rises. | Room ____ °C / TC ____ °C |
| 2 | [ ] | Start a hold. Press the front button. | Contactor closes, then opens in < 1 s. | ____ s |
| 3 | [ ] | Disconnect the TC for 2 s during heating. | Heating continues. Bad-reading count rises. | Count ____ |
| **4** | [ ] | **Leave the TC disconnected for 5 min during a hold. Record the reading.** | **Contactor opens in 5–8 s.** “Thermocouple open” fault. Panel still works. | ____ s / reading __________ |
| 5 | [ ] | Pull the sensor board’s data wire while heating. | Contactor opens in < 10 s. TC fault. | ____ s |
| **6** | [ ] | **Send `kill -9` to Klipper with the SSR on. Repeat with the SSR off and contactor closed.** For the second hold, set the target just below the TC reading. | **Contactor opens in < 6 s both times.** Panel returns showing “interrupted” after each restart. | On ____ s / off ____ s |
| 7 | [ ] | Send `kill -STOP` to Klipper. After 20 s send `kill -CONT`. | Contactor opens in < 6 s. Panel recovers. | ____ s |
| 8 | [ ] | Unplug Expander USB. Wait for the contactor to open, then reconnect. | Contactor opens. Fault shown. Ready unaided within about 90 s of reconnecting. | Ready in ____ s |
| 9 | [ ] | Repeat with panel USB. Note the LCD while unplugged. | Contactor opens. Fault shown. Ready unaided within about 90 s of reconnecting. | ____ s / LCD __________ |
| **10** | [ ] | **Pull Pi power while heating. Restore power after the contactor opens.** | **Contactor opens in < 6 s.** After boot, “interrupted” appears and heat stays off. | ____ s / display ________ |
| 11 | [ ] | Send `TEMPERATURE_WAIT` from Mainsail. Press the front button while it waits. | Contactor opens in < 1 s. | ____ s |
| 12 | [ ] | Lower the heatsink stop limit to 30 °C. Warm the sensor by hand. **Restore the original limit.** | Heatsink fault. Contactor opens. | Trip ____ °C / restored ____ °C |
| 13 | [ ] | Compare heatsink sensor with a thermometer. Check the installed SSR’s datasheet. | Readings agree within instrument accuracy. Ratings support an 80 °C warning and 90 °C stop. | Sensor ____ °C / reference ____ °C / SSR ________ |
| 14 | [ ] | Try a deploy while heating. Once stopped, test a broken release, then rollback. | Deploy refused while heating. Old release returns after failure. Rollback runs the previous release. | Release __________ |
| 15 | [ ] | Switch the contactor 50 times. Check sensor counters for this interval. | Zero bad readings and zero resets or settings rewrites. If any occur, check wiring and noise. | Bad ____ / resets ____ / rewrites ____ |
| 16 | [ ] | Run a 24 h manual hold at room temperature (minimum target 20 °C). Log free memory at 0, 12 and 24 h. | TC stays within 5 °C of target so hold time counts. Steady memory, no restarts or lost connections. | ____ / ____ / ____ MiB |

All 16 must pass to complete [the bench test (#6)](https://github.com/kelchm/klipper-kiln/issues/6).
Then follow [the attended full-power run and first bisque and glaze firings (#7)](https://github.com/kelchm/klipper-kiln/issues/7).
