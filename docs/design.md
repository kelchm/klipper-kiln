# Kiln controller design

*Status: proposed 2026-12-27, for discussion. Merges eight area designs. "Tested" means simulation or desktop builds of Klipper's code. Nothing here has run on the kiln, the Pi or the boards. Background and rejected options: [architecture-decision.md](architecture-decision.md).*

## The parts

| Part | Job |
|---|---|
| Firing core | States, ramps, holds, faults, mid-firing changes. Plain Python, no Klipper, no clock |
| Klipper layer | Thermocouple, heater target, contactor, commands |
| Records | One file per firing |
| Panel | LCD, knob, front button, buzzer, LEDs |
| Web page | Now, Programs, Logbook. Plain files beside Mainsail |
| Simulator and tests | The real module against a simulated kiln |
| Host | NixOS: OS, services, network, secrets, deployment |

Klipper v0.13.0, Moonraker and Mainsail are pinned and unmodified. Our module is added when the system is built. Everything, including the host, lives in this repo.

## How a firing behaves

- **States:** idle, ramp, hold, cooling, complete, fault. Power is on only in ramp and hold, decided in one place.
- **Ramps wait.** The setpoint never gets more than 15 °C ahead of the kiln, up or down.
- **Holds count only at temperature,** within 5 °C of target.
- **Levelling off:** full power for 20 minutes while gaining under 10 °C/h, above 870 °C. The hold then runs at the level reached, the shortfall is shown and recorded, and the program carries on. Below 870 °C the same signs are a "Not heating" fault.
- **Every firing ends:** at most 1.5 × the program time plus 3 h. Manual holds have a set length.
- **Changes while firing:** hold length, target (within 50 °C), skip, pause (resumes by itself after 2 h). They affect this firing only. Hold and target changes can be saved to the program.
- **After any restart the kiln stays off** and shows what was interrupted. A program can be started from any segment.
- **Contactor:** opened by the Expander itself within about 5 s if the Pi stops.
- **Faults:** no reading or exactly 0 °C, a jump, a frozen reading, over 1250 °C, 30 °C above setpoint for a minute, not heating, not cooling, SSR heatsink (warn at 80 °C, stop above 90 °C), run time, internal error. They stay until cleared.
- **Thermocouple glitches** are tolerated for 5 s. Break detection is on, and the chip's settings are read back every 5 s.

## Programs

One JSON file each, in a folder Mainsail can edit. A file is checked when loaded or saved, and a bad one is listed with its problems without affecting the others. A firing takes its own copy at the start. Temperatures keep the °F typed: today's macros round, so 2200 °F shows as 2199.

## Records

Each firing is a numbered, append-only text file: a sample every 10 s, every event, and the program as fired, until the kiln cools to 60 °C. Notes and witness cones go in a second file. Curves use elapsed time, so a wrong clock only affects the date. The web page reads the files directly, so the logbook works with Klipper down.

## Panel and web page

- **Panel:** hold and release the knob to start; one press of the front button stops. The fault alarm repeats until silenced. Main layouts first, rarer screens later.
- **Web page:** live curve against the plan, start, stop and all mid-firing changes, a °F program editor, and the logbook. Old readings never look live.
- Both use the same commands and show only the actions the core allows.

## Cones and finish time

- **Cones:** a range, never a single number. About ±½ cone until witness cones calibrate it. Display only at first. Ending a firing by cone can be offered once three calibrated firings agree within ¼ cone.
- **Finish time:** the schedule at first, then the last firing of the same program. A learning thermal model beat "same as last time" by only 5–8 minutes in simulation, so it is left out.

## Host

A NixOS host defined by a flake in this repo, separate from the `rpi-nixos` fleet for now. The software and the host change in one PR, and the kiln has its own secrets and update pace. The cost is a second copy of some Zero 2 W fixes that `rpi-nixos` already worked out. Copy only what the kiln needs, note the commit it came from, and keep the kiln role a self-contained module so it can move into the fleet later.

The kiln is always on WiFi, but not always at home, so it joins NetBird as its own peer, following the pattern of the GLKVM appliance in home-lab. It differs from the fleet's Pis in four ways:

- **WiFi recovery must not reboot the Pi while heat is on.** The fleet's module reboots after ten failed gateway checks. Its driver reset is harmless, because the boards are on USB. Check that the router at the kiln answers pings, or the module will treat a working network as broken.
- **NetBird,** with a one-off setup key and its own group.
- **Its own secrets key,** because this Pi leaves the house.
- **Metrics and log shipping only after measuring memory** with Klipper, Moonraker and NetBird running.

Known WiFi networks are listed in the encrypted secrets, as on the existing Zero 2 W. The kiln does not host its own network.

**Access**

| From | To | Allowed |
|---|---|---|
| Your devices (`clients`) | Kiln | Web page and SSH |
| Kiln | Home-lab metrics ingest | HTTPS |
| Anyone else on the kiln's WiFi | Kiln | SSH with a key only, for recovery |

- The web page and Mainsail listen on NetBird only, so they need no password and no certificates: NetBird encrypts the traffic and admits only your devices.
- The policy for reaching the kiln must not use the `exclude-home-main` posture check, or it could not be reached from home.
- The metrics ingest shares its address and port with the other household services, so this policy lets the kiln reach their login pages too. Their own logins still apply.
- Without internet, the panel does everything needed to run and stop a firing.

**Deploying** is refused while heat is on. Before a remote deploy, schedule a reboot and use `nixos-rebuild test`, then cancel the reboot once the kiln is reachable. If the change breaks the network, the reboot brings back the old system. Builds run on home-lab's Spark build worker (`nixos-rebuild --build-host spark-nix`), with Hyperion's Linux builder as the fallback.

**Alerts** go through home-lab's Pushover and healthchecks.io: firing stopped, kiln not heard from while firing, heating finished, kiln cool.

## Conflicts settled

| Question | Choice |
|---|---|
| Installer, release switcher (area H) | Replaced by NixOS builds and generations. The "not while firing" check stays |
| ntfy and automatic network switching (area G) | Dropped. Home-lab alerting over NetBird, and known WiFi networks only |
| Disabling `verify_heater` | Replace it with an empty stand-in, not a loose setting |
| Reading history | Files, not commands through Klipper |
| Guarding against stale commands | One change counter in the status. A command based on an old view is refused; stop is always accepted. No receipts or command IDs |
| Segment numbers | From 1 everywhere |
| Mid-firing changes on the web | All of them, not only longer holds |
| HTTPS and login | Neither. The page is reachable only over NetBird |
| Web endpoints | Every one catches all errors: an unhandled one shuts Klipper down |
| Deploying during cooling | Allowed. The record continues with a gap |

## Size

About 8,300 lines (5,500 in `kiln/`, 2,700 in `web/`), plus about 2,400 of simulator and 10,100 of test code, not counting fixtures. That is far more than the macros it replaces, and most of it is the panel, web page and records. The first real firing needs only stages 1 to 3, which leaves out the web page: about 5,500 lines.

## Build order

1. **Platform.** NixOS on a second SD card, running today's macros. Check free memory, thermocouple, both boards, NetBird and a remote deploy. *If it fails, use Raspberry Pi OS.*
2. **Core, Klipper layer, records, simulator.** All on the laptop.
3. **Panel and bench test.** Then the attended full-power run, which is an ordinary program, then an attended bisque with witness cones. Delete the macros after two good firings.
4. **Web page.**
5. **Cones, finish time, alerts.**

Stages 1 and 2 can run side by side.

## Known limits

- A thermocouple that reads steadily low by a modest amount is not detected.
- Levelling off can leave a load a cone or more short. Lingering near the top can also overshoot. Thresholds above 872 °C are simulated until the full-power run.
- After a full Klipper shutdown the LCD may freeze or go blank until Klipper restarts itself, about 10 s later.
- Losing either board ends the firing.
