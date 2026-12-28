# Kiln operator reference

> [!IMPORTANT]
> [Operating](#operating) describes the **new kiln controller**. It has been
> tested in simulation on a laptop. Nothing has run on the live kiln yet.
> The legacy macros stay on the kiln until two good firings are complete
> ([#7](https://github.com/kelchm/klipper-kiln/issues/7)).
> **On the live kiln, read the [macro warnings](#until-the-new-controller-replaces-the-macros) first.**

## Kiln Programs

These are the four supplied schedules. Times are estimates from 68°F to heat
off. Waiting and natural cooling add time. A ↓ marks a descending setpoint.
The heater can still run during a controlled descent.

The new controller drops the old **Test** macro. Use the simulator to try a firing.

### Bisque 06

**23 h 53 min to heat off.** Adapted from Plainsman BQ1000 with slower
ramps through carbon burnout and quartz inversion for thick / hand-built work.
Suitable for all four clays (112, 240, 240G, 420). Required before any glaze
firing if using Kiwi underglaze.

| Step | Rate | Target | Hold |
|---|---|---|---|
| 1 | 60°F/hr | 200°F | 6 h |
| 2 | 80°F/hr | 600°F | — |
| 3 | 100°F/hr | 1100°F | — |
| 4 | 150°F/hr | 1700°F | — |
| 5 | 108°F/hr | 1828°F | 30 min |

Keep the vent partly open through steps 1–4. Run room ventilation throughout
if 112 Brown is in the load.

---

### Glaze 5 Bright

**9 h 34 min to heat off.** Plainsman C04PLTP drop-and-hold with peak
adjusted from cone 04 to cone 5. Use when Kiwi underglaze color matters or
when working with 112 Brown (best surface at cone 5). 240/240G will be slightly
under-vitrified at this cone — fine for decorative pieces, not for functional
ware needing water-tightness.

| Step | Rate | Target | Hold |
|---|---|---|---|
| 1 | 100°F/hr | 250°F | 1 h |
| 2 | 350°F/hr | 2050°F | — |
| 3 | 100°F/hr | 2135°F | 10 min |
| 4 | 900°F/hr ↓ | 2050°F | 30 min |

---

### Glaze 6 Durable

**9 h 40 min to heat off.** Plainsman PLC6DS unchanged. Full
vitrification on 240 / 240G white throwing bodies — use for functional ware.

| Step | Rate | Target | Hold |
|---|---|---|---|
| 1 | 108°F/hr | 250°F | 1 h |
| 2 | 350°F/hr | 2100°F | — |
| 3 | 108°F/hr | 2200°F | 10 min |
| 4 | 900°F/hr ↓ | 2100°F | 30 min |

---

### Glaze 6 SlowCool

**14 h 35 min to heat off.** Plainsman C6DHSC. Same peak as Durable
plus a controlled cool from 2100°F → 1400°F at 150°F/hr (the heater stays
active and modulates the cooling rate). Use for matte or reactive glazes where
crystal development during cooling drives the surface.

| Step | Rate | Target | Hold |
|---|---|---|---|
| 1 | 108°F/hr | 250°F | 1 h |
| 2 | 350°F/hr | 2100°F | 15 min |
| 3 | 108°F/hr | 2200°F | 10 min |
| 4 | 900°F/hr ↓ | 2100°F | 30 min |
| 5 | 150°F/hr ↓ | 1400°F | — |

---

## Operating

### At the panel (Mini12864)

The panel works without a network connection. Turn the knob to select and
click it to choose. The **front button** is separate from the knob.

**To stop immediately, press the front button once.** It bypasses menus and
G-code, with no confirmation. The controller turns off the solid-state relay
(SSR), then opens the contactor about one second later. The button never
clears a fault. A stopped firing cannot resume.

#### Start a firing

| Ready | Review | Release |
|---|---|---|
| ![Ready at 71°F, heat off](images/idle.png) | ![SlowCool step 1 of 5, first target 250°F, peak 2200°F](images/confirm.png) | ![Release to start, turn to cancel](images/armed.png) |

1. At **Ready**, click the knob. Choose a program, or choose **Manual hold**
   and set the target and hold time, clicking after each.
2. Check the chamber temperature, first target and peak. Programs start at
   step 1. To start later, turn to the desired step, check which steps will
   be skipped, then click to return to review.
3. Hold the knob until **Release to start** appears (at least 0.8 seconds).
   Release within 3 seconds of pressing. Turning while pressed cancels.

#### Read a firing

The display stays on the page you choose. Turn right one notch at a time to
move through the three pages, or left to go back. They never cycle on their own.

| 1 · Temperature (default) | 2 · Schedule (one right) | 3 · Diagnostics (two right) |
|---|---|---|
| ![1257°F, ramping to 2100°F on step 2 of 5](images/ramp.png) | ![Setpoint 1261°F, about 9 hours left, progress on the schedule curve](images/ramp_detail.png) | ![Chamber 4°F below setpoint, SSR 62%, coil on, log OK](images/diagnostics.png) |

- **Temperature** shows the chamber reading in large digits. Look below it
  for the target during a ramp or time left during a hold.
- **Schedule** adds the current setpoint, estimated time to heat off and a
  marker on the planned curve. The setpoint moves toward the step target.
- **Diagnostics** shows chamber and heatsink temperatures, setpoint,
  deviation, SSR power percentage, contactor coil state, elapsed time,
  sensor problems and log status.

| Waiting | Holding | Levelled off |
|---|---|---|
| ![Waiting, chamber 27°F low](images/waiting.png) | ![Seven minutes of hold left at 2100°F](images/hold.png) | ![Levelled off below 2200°F with a heatsink warning](images/levelled_off.png) |

**Waiting** means the schedule is giving the kiln time to catch up. On a
ramp the setpoint can lead the chamber by up to 27°F (15°C) in either
direction. During a hold, **Wait** on the first page or **Hold waits** on the
second means the clock has paused. It counts only while the chamber is
within ±9°F (±5°C) of the hold temperature.

**Levelled off** means the climb stalled above 1598°F (870°C). The controller
runs any hold at the temperature reached, records the shortfall and continues.
Check the reached and requested temperatures at the end. A similar stall at
or below 1598°F trips **Not heating**.

| Natural cooling | Finished with a shortfall |
|---|---|
| ![Heat off, cooling to 212°F](images/cooling.png) | ![Complete at 210°F, reached 2174°F of 2200°F](images/complete.png) |

**Cool ↓** is a controlled ramp with heat available. **Heat off** and
**Cooling to 212°F** mark natural cooling on these four programs. At 212°F
(100°C) the controller can show **COMPLETE**. **This says nothing about
whether it is safe to open the lid.** Click and choose **Acknowledge** to
dismiss the result.

#### Change a firing

Click the knob during a ramp or hold. Turn to an action and click to select it.

![Firing menu with Change hold, Change target, Pause, Skip step and Abort firing](images/changes.png)

- **Change hold** adds or subtracts time on this step. Check the new time
  remaining and click to apply. Shortening past the time served ends the hold.
- **Change target** lets you turn to a new temperature and click to apply.
  Stay within ±90°F (±50°C) of this step’s target when the program started.
  Repeated changes cannot move that limit or reverse a ramp. A manual hold
  has its own range of 68–2246°F.
- **Pause** stops the step clock. **Heat stays on.** Click to confirm.
  Choose **Resume** to continue, or the controller resumes after 2 hours.
- **Skip step** shows the next target and hold. Hold until **Release to skip**
  and release. Skipping the last step turns heat off.
- **Abort firing** — hold the knob until
  **Release to abort**, then release. The front button stops the firing in one press.
- **Save to program** keeps hold and target edits for future firings. Click
  to save. Otherwise changes apply only to this firing.

#### Faults and restarts

| Fault | Interrupted by restart |
|---|---|
| ![Fault, no thermocouple signal, click to silence](images/fault.png) | ![Stopped on SlowCool step 3, heat off](images/interrupted.png) |

**FAULT** shows the cause. Click the knob once to silence the repeating
alarm. **Investigate and correct the cause before clearing.** Click again
to review **Clear fault?**, then hold until **Release to clear** and release.
Clearing the fault does not restart the firing.

**STOPPED** after a restart shows the interrupted program and step. Heat
stays off. Check the kiln and load before deciding whether to start a new
firing. Selecting a later step skips earlier steps entirely.

When status is over 3 seconds old, the panel turns off the LEDs and shows
**OFFLINE** with **No fresh data**, **Check the kiln** and **Use front stop**.

| LEDs | Meaning | Sound |
|---|---|---|
| Green | Ready, brighter green when finished | Four rising notes when the kiln reaches its cooling threshold, including after an abort |
| Amber | Ramp, including controlled cooling | Three rising notes at start, then a chirp at each step change |
| Orange | Hold or pause | |
| Teal | Natural cooling | |
| Red | Fault | Alternating high and low notes every 10 seconds until silenced |
| White flash | Aborted | Three falling notes |

A shortfall alternates the state color with amber. Hold and release the knob
on a normal status page for **Brightness** and **Chimes**. Turning chimes
off leaves the abort sound and fault alarm enabled.

### On the web page

Open `/kiln/` on the kiln over NetBird. No separate login is required.

#### Now

Check **Live** and the age of the last update at the top right. The solid
orange line shows measured temperature against the dashed blue plan. The
highlighted step and **Until heat off** estimate show how far along you are.

![Now showing Bisque climbing through step 4 with measured temperature and plan](images/web-bisque-firing.png)

**Stale** appears if status is over 3 seconds old, the connection drops or
Klipper is no longer ready. Live readings and firing controls disappear
except for **Stop firing**, which may not reach the kiln. Follow the warning
**“Check the kiln. Use its front button to stop.”**

- To start, select **Choose a program**, open a program and select **Review start**.
  Check **Start from step**, the chamber reading and any skipped steps.
  For **Manual hold**, enter the target and minutes instead. Check **I checked
  the kiln, load and starting step in person**, then select **Start firing**.
- **Adjust** offers **+5 min**, **+10 min**, **+15 min** or a custom amount
  to **Add** or **Subtract**. You can also **Set target**, **Pause**,
  **Resume** or **Skip step**. Use **Save changes to program** to keep edits.
- **Stop firing** asks for confirmation. Select **Stop firing** again to end
  the firing. At the kiln, the front button stops it in one press.
- After correcting the cause of a fault, select **Clear fault**. After a
  firing finishes or is interrupted, select **Acknowledge**.

Here, adding five minutes changed SlowCool’s first hold from 1 h to 1 h 05 min.
Check both the time remaining and the highlighted step after an adjustment.

![SlowCool holding at the first step after adding five minutes](images/web-hold-adjusted.png)

#### Programs

Choose **+ New** or open a program and select **Edit program**. Enter the
rate in °F/h (or choose **Full speed**), target in °F and hold in minutes
for each step. The curve and nominal duration update as you edit. Natural
cooling follows automatically, outside that duration. Leave **Complete at °F**
blank for 212°F.

Fix highlighted problems inline, then **Save**. A firing in progress keeps
its own copy. Invalid files appear separately with their problems, and the
other programs remain available.

#### Logbook

Open a firing to see its full recorded curve, including cooling. Gaps stay
blank. Expand **Program as fired** or **Events** to check the schedule and
timeline. **Export CSV** downloads the samples.

The Logbook reads static files directly from `/kiln/records/`, so you can
read records even with Klipper down. With Klipper connected, edit **Load**
and **Firing notes** under **Observations**. Choose **+ Witness cone** for
each cone and enter **Shelf**, **Cone** and **Bend** (Standing, 1–6 o’clock
or Flat). Select **Save observations**.

![Bisque record with the full cooling curve, expanded Events and Observations form](images/web-logbook-bisque.png)

---

## Until the new controller replaces the macros

- **"COMPLETE" does not mean safe to open.** All four firing programs show it with the last setpoint still at 1400–2100°F.
- **Don't use `KILN_ESTOP` to stop a program.** It doesn't stop the program runner, which turns the heater back on within seconds. Use the front button, **Abort program** or `KILN_ABORT`.
- **Stay with the kiln during `PID_CALIBRATE`.** It blocks the front button, the abort commands and the fault watchdog until it ends. Mainsail's emergency stop and the breaker still work.
- **An overshoot does not trip anything below 1250°C (2282°F).** If the SSR fails on, the kiln keeps heating until the program ends, and a manual hold has no end. Check on it during a firing.
- **Clicking a program in the legacy LCD menu starts it immediately**, with no review or confirmation. The heatsink fault trips at 80°C (90°C on the new controller). Use the legacy menu or Mainsail to check the cause of a fault or acknowledge it.
