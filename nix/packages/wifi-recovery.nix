# Adapted from kelchm/rpi-nixos@bf5c9a4 modules/hardware/wifi-recovery.nix, which
# explains the brcmfmac faults behind it. Two differences:
#   - It never reboots unless kiln-heat-check says heat is off.
#   - It reboots only if WiFi has worked since the last boot. The kiln travels,
#     and with no known network in range it would otherwise reboot for ever.
# Reloading the driver is safe during a firing: both boards are on USB.
{
  writeShellApplication,
  coreutils,
  findutils,
  gawk,
  heatCheck,
  # Everything that touches hardware or the system, so the tests can fake it.
  systemTools,
  runDir ? "/run/wifi-recovery",
  logDir ? "/var/log/wifi-recovery",
}:
writeShellApplication {
  name = "wifi-recovery";
  runtimeInputs = systemTools ++ [
    heatCheck
    coreutils
    findutils
    gawk
  ];
  text = ''
    run=${runDir}
    state=$run/failures
    worked=$run/worked
    pending=$run/watchdog-pending
    logdir=${logDir}
    mkdir -p "$run"
    mkdir -p "$logdir" || true

    # The journal is in RAM, so keep a short record on the card. Best effort.
    snapshot() {
      {
        f="$logdir/$(date +%Y%m%dT%H%M%S)-$1.log"
        {
          iw dev wlan0 link
          ip addr show wlan0
          mkdir -p /run/wpa_supplicant/client
          wpa_cli -p /run/wpa_supplicant/control -i wlan0 status
          journalctl -b -k --since -30min --no-pager
          journalctl -b -u wpa_supplicant -u dhcpcd --since -30min --no-pager
        } > "$f" 2>&1
        find "$logdir" -name '*.log' -printf '%T@ %p\n' | sort -rn | tail -n +21 | cut -d' ' -f2- | xargs -r rm -f
        sync
      } || true
    }

    # Fails if brcmfmac didn't unload, since the chip then wasn't reset. Its
    # vendor module holds it, so that goes first. Attaching needs 128 KiB of
    # contiguous memory, hence the compaction.
    reload_driver() {
      unloaded=0
      mapfile -t holders < <(find /sys/module/brcmfmac/holders -mindepth 1 -printf '%f\n' 2>/dev/null)
      modprobe -r "''${holders[@]}" brcmfmac || { echo "brcmfmac did not unload"; unloaded=1; }
      sync
      echo 1 > /proc/sys/vm/drop_caches || true
      echo 1 > /proc/sys/vm/compact_memory || true
      modprobe brcmfmac
      return "$unloaded"
    }

    may_reboot() {
      if ! [ -e "$worked" ]; then
        echo "not rebooting: WiFi has not worked since boot"
        return 1
      fi
      # Anything but a clear "off" keeps the Pi up.
      if ! heat=$(kiln-heat-check); then
        echo "not rebooting: heat is $heat"
        return 1
      fi
    }

    reboot_or_reload() {
      if may_reboot; then
        snapshot reboot &
        for _ in $(seq 30); do kill -0 $! 2>/dev/null || break; sleep 1; done
        # A firing may have started in the meantime.
        if may_reboot; then
          echo "rebooting"
          systemctl reboot
          return 0
        fi
      fi
      reload_driver
    }

    # Count a failed check; step is its place on the ladder.
    fail() {
      n=$(( $(cat "$state" 2>/dev/null || echo 0) + 1 ))
      echo "$n" > "$state"
      step=$(( (n - 1) % 10 + 1 ))
    }

    # A firmware watchdog can leave wlan0 associated but losing most frames.
    # It stays pending until a reload has unloaded the driver.
    fired=$(journalctl -b -k --cursor-file="$run/kernel-cursor" --grep "PSM's watchdog has fired" -o cat --no-pager || true)
    if [ -n "$fired" ] || [ -e "$pending" ]; then
      touch "$pending"
      fail
      echo "brcmfmac firmware watchdog fired, check $n"
      snapshot psm-watchdog
      if [ "$step" -eq 10 ]; then
        if reboot_or_reload; then rm -f "$pending"; fi
      elif reload_driver; then
        rm -f "$pending"
      fi
      exit 0
    fi

    # A missing wlan0 counts as a failure too.
    gw=$(ip -4 route show default dev wlan0 2>/dev/null | awk '{print $3; exit}') || gw=""
    if [ -n "$gw" ] && ping -c 3 -W 2 -I wlan0 "$gw" >/dev/null 2>&1; then
      touch "$worked"
      if [ -s "$state" ]; then
        echo "wlan0 recovered after $(cat "$state") failed checks"
        rm -f "$state"
      fi
      exit 0
    fi

    fail
    echo "gateway ''${gw:-(no default route)} unreachable, check $n"

    case $step in
      3) snapshot restart-supplicant; systemctl restart wpa_supplicant ;;
      6) snapshot reload-driver; reload_driver || true ;;
      10) reboot_or_reload || true ;;
    esac
  '';
}
