# The kiln on NixOS

*Status: 2026-12-28. The system and SD card image build, and the checks below pass in a sandbox and a VM. **Nothing here has run on the Pi, the boards or the kiln, and the kiln has not joined NetBird.** The Raspberry Pi OS card stays as it is, and is the fallback. Design: [design.md](design.md#host). Tracking issue: [#10](https://github.com/kelchm/klipper-kiln/issues/10).*

The host is called `kiln`, not `duncan0`, so that SSH doesn't report a changed host key each time the cards are swapped. For now it runs today's macros from `config/`. The Python module is packaged too, and [one option](#switching-to-the-python-module) moves the kiln over to it.

## What waits on the owner

1. [NetBird group, setup key and policies](#1-create-the-netbird-objects)
2. [The kiln's age key and encrypted WiFi passwords](#2-create-the-secrets)
3. [A second SD card](#3-build-and-flash-the-card)
4. [First boot, hardware checks and a memory measurement](#4-first-boot)
5. [One real deploy and one deliberate rollback](#deploying)
6. [The switch to the Python module](#switching-to-the-python-module), for the bench test and the first two firings ([#6](https://github.com/kelchm/klipper-kiln/issues/6), [#7](https://github.com/kelchm/klipper-kiln/issues/7))

## What is where

| Path | Holds |
|---|---|
| `flake.nix`, `flake.lock` | Inputs, locked to the revisions `kelchm/rpi-nixos` runs on a Zero 2 W (its commit `bf5c9a4`) |
| `nix/hosts/kiln.nix` | The host: which modules, its name, its secrets file |
| `nix/hardware/` | Zero 2 W: boot config, WiFi driver, the NixOS 26.11 bridge |
| `nix/modules/roles/kiln.nix` | The kiln role. It assumes nothing about the host, so it can move to `rpi-nixos` later |
| `nix/modules/` | Base system, secrets, WiFi, WiFi recovery, NetBird, power log |
| `nix/packages/` | Klipper v0.13.0, its Linux MCU, the packaged macro config, the Python module and its config, `kiln-heat-check` |
| `nix/tests/` | The checks |
| `nix/deploy.sh` | Remote deploys |

Files copied from `rpi-nixos` name the commit they came from.

## How it behaves

- **Klipper is v0.13.0 (`61c0c8d2`),** the source the boards' firmware was built from. The Linux MCU that reads the thermocouple is built from the same source and runs as `klipper-mcu.service`. Change this version only together with the firmware on both boards.
- **Nothing the kiln needs waits for the network.** Klipper, the MCU and Moonraker start without WiFi.
- **The web page is on NetBird only.** nginx listens on every interface, so this rests on the firewall, which opens port 80 on `wt0` alone. Moonraker listens on loopback and trusts only NetBird's address ranges, and nginx refuses requests that come from other websites. SSH, by key only, is open on WiFi too.
- **Config comes from Git.** `config/` is packaged when the system is built, without `network.cfg` and the LCD menu that used it. Edits made in Mainsail don't last. `SAVE_CONFIG` values do, in `/var/lib/kiln/config/printer.cfg`.
- **Logs:** Klippy's log is on the card, in `/var/lib/kiln/logs`, for five days. The system journal is in RAM and is lost at power-off.
- **Metrics and log shipping are not set up.** They wait for the memory measurement.

`kiln-heat-check` decides whether heat is on. It exits 0 for off, 10 for on and 20 for "cannot tell", and everything that could disturb a firing needs a 0: reboots by WiFi recovery, deploys, and weekly card maintenance. It reads whichever is present of today's macros and the Python module, or both:

- **Macros:** the state, heater target, heater power and contactor. Today's macros keep the contactor closed while cooling, so that counts as on.
- **Module:** `state`, `contactor`, `duty` and `tick_mono_s` from the `kiln` status object.

Any sign of heat means on. Off needs every one of those values, all saying off, and a module tick at most 10 seconds old. Anything missing, malformed or stale is "cannot tell". If Klipper is stopped, or reports an error or shutdown, heat is off.

**WiFi recovery** checks the router once a minute. After 3 failures it restarts WiFi, after 6 it reloads the driver, and after 10 it reboots, then starts over. It reloads the driver instead of rebooting if heat is not certainly off, or if WiFi hasn't worked since the last boot, so a kiln with no known network in range doesn't keep rebooting.

## Switching to the Python module

`kiln.controller` chooses what runs the firings. It is `"macros"` until the owner changes it, and the macros stay in the repo until two good firings are done. **The module has not run on the Pi, the boards or the kiln.** Its tests use simulated boards.

| | `"macros"` | `"module"` |
|---|---|---|
| Klipper config | `config/`, without `network.cfg` | `nix/packages/module-config.nix`: the same boards and pins, no macros |
| Added to Klipper | Nothing | `kiln/`, as `klippy/extras/kiln`. Klipper's own files don't change |
| Front panel | Klipper's display and menus | The module's own |
| Web page | Mainsail at `/` | Mainsail at `/`, the kiln page at `/kiln/`, firing records at `/kiln/records/` |

To switch, add this line to `nix/hosts/kiln.nix`, merge it, and [deploy](#deploying) with the kiln cold:

```nix
kiln.controller = "module";
```

`deploy.sh` always builds the `kiln` host, so that line is the whole switch. Removing it goes back. `kiln-module` is the same host with the option already set, for building and for a [separate card](#3-build-and-flash-the-card) with `packages.aarch64-linux.sdImageModule`.

After the first deploy with the module:

- [ ] `kiln-heat-check` says `off` and shows `module=idle`.
- [ ] The panel shows the idle screen, and its temperature matches the web page.
- [ ] `http://<kiln>/kiln/` opens over NetBird and lists four programs.
- [ ] From a laptop on the kiln's WiFi **with NetBird off**, `curl -m 5 http://<WiFi address>/kiln/` times out.
- [ ] The [bench test](first-power-runbook.md), before any firing.

What it keeps in `/var/lib/kiln`, which no deploy or switch deletes:

- **`programs/`:** the four starter programs are copied from `programs/` only when missing. Edited ones are never overwritten, so a later change to a starter program in Git does not reach the kiln. One deleted on the panel or web page, or through the module's API, leaves `<id>.json.deleted` behind and is not copied again. Mainsail shows this folder as `programs` among its config files. Deleting a starter program there leaves no such file, so it is back the next time Klipper starts.
- **`records/`:** one set of files per firing. nginx serves them read-only, also when Klipper is down.
- **`fault.json`:** a fault that hasn't been cleared yet.

The panel, web page and records show the Git commit the system was built from.

## Build and check

Builds need an `aarch64-linux` builder. These use `spark-nix` and leave the result there:

```sh
nix build --accept-flake-config --eval-store auto --store ssh-ng://spark-nix --no-link --print-out-paths \
  .#packages.aarch64-linux.toplevel
```

Replace the last line with any of these:

| Output | What it proves |
|---|---|
| `packages.aarch64-linux.{klipper,klipper-mcu,toplevel,sdImage}` | It builds |
| `packages.aarch64-linux.{toplevelModule,sdImageModule}` | The same host with the Python module builds |
| `checks.aarch64-linux.macro-config` | The packaged macros load in this Klipper, against the command sets of both boards and the Linux MCU |
| `checks.aarch64-linux.module-config` | The Python module and its config load in the same way, and the boards, pins, heater settings and temperature limits are those of the macros and of the simulator |
| `checks.aarch64-linux.heat-check` | Every heat state, including no answer and nonsense, gets the safe verdict |
| `checks.aarch64-linux.wifi-recovery` | It never reboots with heat on or unknown |
| `checks.aarch64-linux.deploy` | Against a fake kiln, `deploy.sh` never deploys with heat on, keeps the rollback timer when the new system is unhealthy, and makes only a tested system the boot default |
| `checks.aarch64-linux.deploy-vm` | The same script works over real SSH, sudo and systemd between two VMs, and refuses a system whose activation fails |
| `checks.aarch64-linux.{firewall,firewall-module}` | The host's own firewall rules open port 80 on `wt0` alone, and it won't build with port 80 open elsewhere |
| `checks.aarch64-linux.vm` | The services start offline, secrets decrypt, and the web page is unreachable from WiFi |
| `checks.aarch64-linux.vm-module` | Switching from the macros to the module works. With the thermocouple and Expander simulated and no panel, Klipper is ready, heat goes on and off, the owner's programs survive, and the web page and records are served on NetBird only |
| `checks.aarch64-linux.host-with-secrets` | The host builds with a secrets file present |

Without `spark-nix`, drop `--eval-store` and `--store` to use the Mac's own Linux builder.

## First install

### 1. Create the NetBird objects

In NetBird's dashboard:

- [ ] A group for the kiln, such as `kiln`, holding only this peer.
- [ ] A **one-off** setup key that adds the peer to that group. Set an expiry that leaves time for the first boot. Don't use an ephemeral key: NetBird deletes ephemeral peers that stay offline.
- [ ] Policy `clients` → `kiln`: TCP 80 and TCP 22. **Do not attach the `exclude-home-main` posture check,** or the kiln can't be reached from home.
- [ ] Policy `kiln` → the home-lab metrics ingest: TCP 443. It can wait until metrics are set up. That address and port are shared with the household services, so this also lets the kiln reach their login pages. Their own logins still apply.
- [ ] Check that the built-in all-to-all policy is still off. Otherwise the policies above limit nothing.

### 2. Create the secrets

The kiln gets its own age key, never the `rpi-nixos` fleet key. Run this from `nix/`:

```sh
cd nix
nix shell --inputs-from .. nixpkgs#age nixpkgs#sops
umask 077
age-keygen -o ~/kiln-age-key.txt     # prints the public key
```

1. Save the contents of `~/kiln-age-key.txt` in 1Password. Every reflash needs it.
2. In `nix/.sops.yaml`, replace the two placeholders with your own age public key and the kiln's.
3. Run `sops secrets/kiln.yaml` and fill in `netbird-setup-key` and `wifi-networks`, as shown in [nix/secrets/README.md](../nix/secrets/README.md). Include every place the kiln goes.
4. Check that the file is encrypted, then `git add` it. Nix only sees files that Git knows about.

```sh
grep -c 'ENC\[' secrets/kiln.yaml    # must print at least 2
git add .sops.yaml secrets/kiln.yaml
```

### 3. Build and flash the card

Use a **second** card. Keep the Raspberry Pi OS card untouched.

```sh
image=$(nix build --accept-flake-config --eval-store auto --store ssh-ng://spark-nix --no-link --print-out-paths \
  .#packages.aarch64-linux.sdImage)
nix copy --no-check-sigs --from ssh-ng://spark-nix "$image"

diskutil list                        # find the card, and be sure of it
diskutil unmountDisk /dev/diskN
zstdcat "$image"/sd-image/*.img.zst | sudo dd of=/dev/rdiskN bs=4m
diskutil eject /dev/diskN
```

Put the card back in so that `FIRMWARE` mounts, then add the kiln's key:

```sh
cp ~/kiln-age-key.txt /Volumes/FIRMWARE/sops-host-key
diskutil eject /dev/diskN
rm ~/kiln-age-key.txt                # once it is in 1Password
```

On first boot the Pi moves the key to `/var/lib/sops-nix/host-key.txt` and deletes it from `FIRMWARE`.

### 4. First boot

Do this with the kiln cold and its breaker off. Swap the card, power on and allow a few minutes: the first boot also grows the filesystem.

```sh
ssh kelchm@kiln.local                # on the kiln's WiFi
ssh kelchm@kiln.netbird.cloud        # over NetBird; use the name the dashboard shows
```

If the dashboard shows another name, add it to `kiln.web.hostNames` in `nix/hosts/kiln.nix`. The web page answers only to names listed there and to IP addresses.

- [ ] `systemctl --failed` lists nothing.
- [ ] `netbird status` shows Management and Signal connected. Then revoke the setup key.
- [ ] `lsusb -t` shows `dwc2` as the USB driver, and both boards are in `/dev/serial/by-id/`.
- [ ] `/dev/spidev0.0` exists, and `gpiodetect` lists the Pi's main GPIO controller as `gpiochip0`, where Klipper looks for the thermocouple's chip select.
- [ ] `iw dev wlan0 get power_save` says `off`.
- [ ] Mainsail opens over NetBird, Klipper is ready, and the thermocouple reads room temperature.
- [ ] From a laptop on the kiln's WiFi **with NetBird off**, `curl -m 5 http://<WiFi address>/` times out and SSH works.
- [ ] `kiln-heat-check` says `off`.
- [ ] The router answers pings. If it doesn't, WiFi recovery will treat a working network as broken: it would restart WiFi and reload the driver every few minutes. Do this at each place the kiln goes:

  ```sh
  ping -c 3 "$(ip -4 route show default dev wlan0 | awk '{print $3; exit}')"
  ```

- [ ] Memory, after 30 minutes with Mainsail open. Record it in [#10](https://github.com/kelchm/klipper-kiln/issues/10):

  ```sh
  free -m; swapon --show; ps -eo rss,comm --sort=-rss | head -12
  ```

If memory is too tight, the fallback is the Raspberry Pi OS card.

## Deploying

```sh
nix/deploy.sh --dry-run              # builds, reads the kiln's state, changes nothing
nix/deploy.sh                        # --host user@address if not over NetBird
```

It refuses unless `kiln-heat-check` says heat is off. Then it:

1. builds on `spark-nix` and copies the result to the kiln, which changes nothing there;
2. checks heat again and starts `kiln-deploy-rollback.timer`, which reboots the kiln after 5 minutes;
3. starts the new system with its own `switch-to-configuration test`, which leaves the boot default alone. This runs in a systemd unit on the kiln, so it finishes even if NetBird restarts and drops the connection;
4. opens a new SSH connection and checks that the kiln hasn't rebooted, that step 3 succeeded, that Klipper, `klipper-mcu`, Moonraker, nginx and NetBird are running, and that Klipper is ready again if it was before;
5. stops the timer and confirms that it stopped;
6. checks heat a third time and makes that same system the boot default, without building or restarting anything again.

If step 3 or 4 fails, the timer keeps running and the reboot brings back the old system. Don't start a firing during those 5 minutes. To keep the kiln up instead, once you have checked that it is healthy:

```sh
sudo systemctl stop kiln-deploy-rollback.timer
```

If step 6 is refused or fails, the new system is running and healthy, but a reboot may bring back the old one. Deploy again once heat is off.

**Nothing overrides heat that is on.** `--allow-unknown-heat` is for emergencies, when `kiln-heat-check` cannot tell, such as when Moonraker is down, and someone at the kiln has confirmed that heat is off. Klipper may restart, which ends a firing.

### Rollback drill

```sh
nix/deploy.sh --drill                # stops after step 4 and leaves the timer running
```

Deploy a visible change, such as an extra package. About 7 minutes later, `readlink -f /run/current-system` on the kiln should show the old system again. Do this once before relying on it.

### Undoing a finished deploy

With heat off, on the kiln:

```sh
kiln-heat-check && sudo nixos-rebuild switch --rollback
```

If it no longer boots, an older generation can be chosen in the boot menu on a serial console, or go back to the Raspberry Pi OS card.

## Later

- **Metrics and logs:** port the `rpi-nixos` profiles once memory allows. The kiln doesn't use NetBird's DNS, so it will need another way to resolve the ingest's name.
- **The NixOS 26.11 bridge** in `nix/hardware/platform.nix` can go once `nixos-raspberrypi` tags a release built on 26.11.
