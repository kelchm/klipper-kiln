# Interface contract

*What the core (#2), Klipper layer (#3), records (#4), panel (#5), web page (#8) and later cones, finish times and alerts (#9) agree on. Behaviour is settled in [design.md](design.md); where the two disagree, design.md wins. Nothing here has run on real hardware.*

Every example lives in [`tests/fixtures/contract/`](../tests/fixtures/contract/) and is checked in CI. Build and test against those files. Change this document, the fixtures and their test together, in one PR.

## Rules for everything

| Topic | Rule |
|---|---|
| Units | Seconds, °C and °C/h. Names end in `_s`, `_c` or `_c_per_h`. Only the panel, the web page and refusal texts use °F |
| Rounding | Targets and rates have two decimals, so every whole °F survives: `c = round((f - 32) * 5 / 9, 2)`, shown as `round(c * 9 / 5 + 32)`. Rates and differences use the factor alone |
| Segment numbers | From 1 everywhere: status, commands, events, records and screens. `null` when there is no segment |
| Missing | `null`, never 0 and never a repeated old value |
| Numbers | Finite. NaN and infinity are not JSON |
| Cones | Text, because `"06"` and `"6"` differ: `"022"` to `"01"`, then `"1"` to `"10"` |
| Extra fields | Readers of the status, events and records ignore fields they don't know, so fields can be added. Program files and command arguments are the opposite: an unknown field is refused |

## 1. Program files

One file per program, `<id>.json`, in a folder Mainsail can edit. Examples: `programs/`.

```json
{
  "format": 1, "id": "glaze_6_durable", "rev": 1, "name": "Durable", "cone": "6",
  "notes": "", "cool_to_c": null,
  "segments": [
    {"rate_c_per_h": 60.0, "target_c": 121.11, "hold_s": 3600, "label": "Preheat"},
    {"rate_c_per_h": null, "target_c": 1148.89, "hold_s": 0, "label": "Climb"}
  ]
}
```

| Field | Allowed | If left out | Problem text |
|---|---|---|---|
| `format` | 1 | refused | `format must be 1` |
| `id` | `[a-z0-9][a-z0-9_]{0,31}`, same as the file name | refused | `id must be 1-32 characters: a-z, 0-9 and _`, or `id does not match the file name` |
| `rev` | Whole number from 0 | 0 | `rev must be a whole number` |
| `name` | 1–24 printable characters | refused | `name must be 1-24 characters` |
| `cone` | A cone, or `null` | `null` | `Unknown cone` |
| `notes` | Up to 4000 characters | `""` | `notes must be text, up to 4000 characters` |
| `cool_to_c` | 20–300, or `null` for 100 | `null` | `cool_to_c must be 20 to 300` |
| `segments` | 1–20 | refused | `A program needs 1 to 20 segments` |
| `rate_c_per_h` | 1–3000, or `null` for full speed | refused | `Segment 2: rate must be 1 to 3000 C/h, or null for full speed` |
| `target_c` | 20–1230 | refused | `Segment 2: target must be 20 to 1230 C` |
| `hold_s` | Whole number, 0–86400 | 0 | `Segment 2: hold must be 0 to 24 h` |
| `label` | Up to 60 characters | `""` | `Segment 2: label must be text, up to 60 characters` |

- **No segment type.** A segment cools if its target is below the previous segment's. The first always heats. Final cooling is automatic and is not a segment.
- **All problems are reported at once,** in the order above, segment by segment. Unknown fields come first: `Unknown field 'x'`, `Segment 2: unknown field 'x'`. `true` is not a number.
- **Length.** A program with no other problem is refused above 72 h: `Longer than 72 hours`. This is its nominal time: from 20 °C, ramps at their rate, full speed counted as 200 °C/h, plus holds.
- **A bad file** is listed with its problems and affects nothing else. An unreadable one has the single problem `Can't read the file: <reason>`.
- **Saving** writes every field, rounds targets and rates to two decimals, and raises `rev` by one. The caller sends the `rev` its edit started from, 0 for a new program. Any other value is a conflict. A bad file counts as `rev` 0, so it can be replaced. Whenever `rev` 0 is sent and `<id>.json.deleted` is readable with a valid `rev`, the new file gets that `rev` plus one, so deleting and creating again never reuses a `rev`.
- **Deleting** renames the file to `<id>.json.deleted`. Restore it by renaming it back.
- **`digest`** says exactly which program was shown, because an edit in Mainsail can leave `rev` as it was. It is the first 16 characters of the lowercase hex SHA-256 of the program as loaded, with left-out fields filled in: `json.dumps(program, sort_keys=True, separators=(",", ":"))`. The module works it out on every read and never writes it to the file, where it would be an unknown field. Screens send back the one they were given and never compute it: JavaScript writes `60.0` as `60`.
- **A firing uses its own copy** from the start. Saving or deleting the file changes nothing in it.
- The folder is read at startup and on every `programs` command. `start` always reads and checks its file again, and fires exactly what it just read.

## 2. Status: `printer.kiln`

Examples: `status/`. Each wraps the status as Klipper returns it, with `eventtime`.

**Every key is always present,** from the first status after startup. Klipper fixes the list of keys when a client subscribes, then sends only top-level keys whose value changed (`webhooks.py`, `_do_query`). So a client replaces a whole top-level value, including with `null`, and never merges inside one. The layer builds one snapshot per tick or accepted command, never edits one it has handed out (Klipper would miss the change), and computes nothing in `get_status`.

A value JSON can't encode shuts Klipper down (`webhooks.py`, `send`), so check before publishing.

### The firing

These describe the current firing, or the last one since Klipper started, until the next start. "None" below means there hasn't been one.

| Key | Type | Meaning |
|---|---|---|
| `state` | text | `idle`, `ramp`, `hold`, `cooling`, `complete`, `fault`. Heat is allowed only in `ramp` and `hold`. `cooling` means heat off; a controlled cool is a `ramp` |
| `waiting` | bool | The setpoint or hold clock is waiting for the kiln |
| `paused` | bool | Paused; `state` stays `ramp` or `hold` |
| `change` | int | Rises by one with every event and never with a reading. Starts at a random number from 1 to `2**31 - 1` each time Klipper starts, so a number from before a restart doesn't match and JavaScript always holds it exactly |
| `actions` | list | Commands that make sense now (section 4). Screens show these and no others |
| `target_range_c` | `[low, high]` or null | Where `adjust_target` may put this segment's target. Null when not heating |
| `pause_left_s` | int | Until a pause ends by itself. 0 when not paused |
| `levelled_off_c` | number or null | The level this segment is running at instead of its target |
| `outcome` | text or null | What first ended the heating: `finished`, `aborted`, `fault`. Null until then. Clearing a fault doesn't change it. Also `fault` when a fault from before a restart is latched again |
| `program` | text or null | The program file's id. **Null for a manual hold,** which has no file |
| `name` | text or null | Program name, `"Manual"` for a manual hold. Null means none |
| `cone`, `rev` | text, int; or null | From the program |
| `start_segment` | int or null | Where the firing was started |
| `start_c` | number or null | Kiln temperature at the start |
| `segment` | int or null | The current segment, or the last one run |
| `plan` | list | All segments, with this firing's changes. Each has the four segment fields. `[]` if none |
| `short` | list | Targets not reached: `{segment, reached_c, wanted_c}`. Kept until the next start |
| `changed` | bool | The plan has changes not saved to the program |
| `cooling_ramp` | bool | In a `ramp` that goes down |
| `segment_start_c` | number or null | Where this segment's ramp began |
| `setpoint_c` | number or null | Null when not heating |
| `temp_c` | number or null | The last good reading. **Live only by the rules in section 3** |
| `peak_c` | number or null | Highest reading of the firing |
| `elapsed_s` | int | Time since the start. Stops when heating ends |
| `hold_left_s` | int | Hold time left in this segment; during its ramp, the whole hold. 0 when not heating |
| `limit_s` | int | `elapsed_s` at which the run-time fault trips. 0 if none. Set at the start, and only a hold longer than that segment's longest so far moves it (section 4) |
| `cool_to_c` | number | Where cooling ends: the program's, or 100 |
| `fault` | `{code, text}` or null | Set exactly when `state` is `fault` |

**Fault codes:** `no_reading` (also a thermocouple board that doesn't answer), `jumped`, `frozen`, `too_hot`, `over_setpoint`, `not_heating`, `not_cooling`, `heatsink`, `run_time`, `internal`. `text` is one sentence for the operator. Show it for an unknown code.

**An uncleared fault survives a restart.** The layer keeps it in a small state file of its own, which doesn't depend on recording: written when a fault latches, by replacing the file, and removed when it is cleared. At startup the fault is latched again with `outcome` `fault`, none of the old firing and no event. If a firing was interrupted too, the fault comes first: `state` is `fault`, `actions` is only `clear_fault`, and `interrupted` stays visible. Once the fault is cleared, `acknowledge` puts the interruption away. Example: `restarted_fault.json`.

### Outputs, sensor and versions

| Key | Type | Meaning |
|---|---|---|
| `contactor` | bool | Commanded closed. Not proof of its position |
| `duty` | number | Requested power, 0–1. 0 while the contactor is open |
| `heatsink_c` | number or null | SSR heatsink |
| `heatsink_warn` | bool | Above the warning level |
| `tick_mono_s` | number | Klipper's monotonic time at the last completed control tick, once a second in every state |
| `boot_id` | text | Random, new each time Klipper starts. Not the Pi's boot id |
| `sensor` | object | `valid`: the last good reading is at most 3 s old, and the thermocouple board can be set up. `age_s`: its age at the tick, null if there has been none. `bad_readings`, `rewrites`: counts since Klipper started. `problem`: what the thermocouple chip reports now, or null |
| `release` | text | Running version, `"dev"` if unknown |
| `ended_by` | text or null | Who aborted this firing: `panel`, `web`, `console`, `heaters_off`, `restart`, `klipper_shutdown`. Null for any other ending |
| `limits` | object | Constants, so no screen copies them: `min_target_c`, `max_target_c`, `nudge_c`, `min_rate_c_per_h`, `max_rate_c_per_h`, `max_segments`, `max_hold_s`, `max_program_s`, `manual_hold_s`, `pause_max_s`, `holdback_c`, `arrive_c`, `heatsink_warn_c`, `heatsink_max_c` |

### Records, events and later additions

| Key | Type | Meaning |
|---|---|---|
| `record` | object | `id`: the firing being recorded, or null. `error`: why it isn't being saved, or null. `unsaved`: bytes waiting. `clock`: `unset`, `rtc`, `browser`, `ntp`, or null when not recording |
| `interrupted` | object or null | A firing that a restart ended: `{record_id, program, name, cone, segment, elapsed_s, last_temp_c, ended_by}`. `ended_by` is `restart`, `klipper_shutdown` or `power_or_crash`. Stays until the next start or `acknowledge`. It is information only: nothing resumes |
| `events` | list | The last 16 events (section 5), oldest first. Empty after a restart |
| `host`, `cones`, `forecast` | null | Reserved for #9. Treat null as "not available" |

After an interruption `state` is `cooling` or `idle`, or `fault` if one was left uncleared, and the firing fields are empty, because the core knows nothing of the old firing.

**For deploy checks (#10):** heat is on exactly when `state` is `ramp` or `hold`.

## 3. Never show old readings as live

`eventtime`, which Klipper sends with every status, and `tick_mono_s` use the same clock. The Pi's and the phone's wall clocks are never compared.

- **Panel:** `age = reactor.monotonic() - tick_mono_s`.
- **Web page:** on connecting, send `printer.objects.subscribe` and note the browser's monotonic time when *sending* it. From then on `age = reply.eventtime + (now - sent) - tick_mono_s`, with the newest `tick_mono_s`. This can only overestimate, so a burst of delayed messages never looks fresh. If the round trip took over 1 s, subscribe again. Do it again on every reconnect and whenever the page becomes visible.

| Condition | Meaning |
|---|---|
| `age` over 3 s, connection lost, or Klipper not `ready` | **The status is stale** |
| Status not stale, `sensor.valid`, and `sensor.age_s + age` at most 3 s | **The reading is live** |
| Status not stale, reading not live | Show state and fault as live, and a dash for the temperature |

- **When stale,** show no current temperature, setpoint, power, time left or actions, and never a cached idle screen. The last values may be shown only if marked as old, with their age. Say to check the kiln and use its button. `abort` may still be sent; nothing else.
- **When `boot_id` changes,** discard everything held from before, including drafts and pending confirmations.
- **No reply means unknown.** Say so, look at the new status, and never repeat a command automatically.
- Heating continues through bad readings until the last good one is 5 s old, then the core faults. The 5 s run from when that reading was taken, as `sensor.age_s` does, not from the first bad one. A good reading that comes later than that is still a fault. So for 2 s a firing can be live with no live reading.
- `start` and `manual` check `sensor.valid` again when they run, whatever `actions` showed.

## 4. Commands

Examples: `commands.json`. The web calls `printer.kiln.<name>` on Moonraker, which is the Klipper endpoint `kiln/<name>`. G-code is `KILN_<NAME>` with the same arguments in capitals. The panel calls the same function directly. It also reads the program library in-process, with the same data as `programs` and `program_get`, and silences its own fault alarm: muting is neither a command nor in the status. None of them goes through the g-code queue except g-code itself.

**Reply,** always a normal result, never a Klipper error:

```json
{"ok": true, "change": 52008, "error": null}
{"ok": false, "change": 52008, "error": {"code": "refused", "text": "No firing is running", "problems": []}}
```

`change` is the counter afterwards. Extra results sit beside it. G-code raises `text` as its error, with any problems on further lines.

| `code` | When |
|---|---|
| `stale` | `expect_change` is not the current `change`: "The kiln has changed since this was shown, so nothing was done" |
| `refused` | Makes no sense now |
| `bad_request` | An argument is missing, unknown or of the wrong type |
| `invalid` | A program with problems, listed in `problems` |
| `conflict` | Someone else saved first |
| `not_found` | No such program or firing |
| `internal` | Our own bug: "Something went wrong inside the controller". Logged in full |

- **Every endpoint catches every exception** and replies with `internal`. One that escapes shuts Klipper down and ends the firing (`webhooks.py`, `_process_request`).
- **`expect_change`** is an optional whole number on every firing command. It is checked before anything else about the kiln. The panel and web page always send the `change` they were showing.
- **`abort` is always accepted:** whatever `expect_change` says, whatever other arguments it gets, in any state. With nothing to stop it does nothing.
- **While Klipper is shut down or restarting,** every other firing command is refused: "Klipper is restarting". Recording has stopped by then, so what they did could be lost.
- Texts are one sentence. Temperatures in them are whole °F, except in program problems, which use the file's °C.
- A command that must wait for the SD card waits outside the control tick. A `start` that was waiting is refused if there was a stop, a fault or `TURN_OFF_HEATERS` meanwhile.

### Firing commands

Those marked * are in `actions` when they apply. All reply with the plain result above unless noted.

| Command | Arguments | Effect | Refused when |
|---|---|---|---|
| `start` * | `program`, `segment` = 1, `rev` and `digest` optional | Starts from that segment. The panel and web page send the `rev` and `digest` they showed. If either differs from the file just read, it is a `conflict` | "A firing is already running"; "Clear the fault first"; "No thermocouple reading"; "No segment 7"; `not_found` "No program 'x'"; `conflict` "This program was changed since you opened it"; `invalid` "This program has problems" |
| `manual` * | `target_c`, `hold_s` = 14400 | One full-speed segment with a hold of 1 s to 24 h | As `start`; "Target must be 68 to 2246°F"; "Hold must be 1 second to 24 hours" |
| `abort` * | | Heat off | Never |
| `pause` * | | Stays at this temperature, hold clock stopped, for up to 2 h. `limit_s` stays put. Nothing if already paused | "No firing is running" |
| `resume` * | | Nothing if not paused | "No firing is running" |
| `skip` * | | Next segment, or heat off after the last | "No firing is running" |
| `adjust_hold` * | `delta_s` | Changes this segment's hold, limited to 0–24 h. Below the time served, the hold ends. A hold longer than this segment's longest so far moves `limit_s` | "No firing is running" |
| `adjust_target` * | `delta_c` | Moves this segment's target | "No firing is running"; "Target must stay between 2010 and 2190°F" |
| `acknowledge` * | | `complete` becomes `idle`, and `interrupted` becomes null. Otherwise, and in `fault`, nothing | Only as above |
| `clear_fault` * | | Clears the latch. A cause that is still there stops the next start | "There is no fault" |
| `save_changes` * | | Writes the changed plan to the program file. Adds `rev` to the reply | "There are no changes to save"; `conflict` "This program was edited since the firing started"; `not_found` "This program was deleted" |

| State | `actions` |
|---|---|
| `ramp`, `hold` | `abort`, `skip`, `adjust_hold`, `adjust_target`, and `pause` or `resume` |
| `idle`, `cooling` | `start`, `manual` |
| `complete` | `acknowledge`, `start`, `manual` |
| `fault` | `clear_fault` |

Also `acknowledge` while `interrupted` is set outside `fault`, and `save_changes` in any state while `changed` is true and `program` isn't null. `start` and `manual` are left out while there is no valid reading. The order means nothing.

- **Target limits:** within 50 °C of the program *as started*, even after `save_changes`, and at most 1230 °C. A ramp can't be turned round. A manual hold can go anywhere from 20 to 1230 °C.
- **Run-time limit:** at the start `limit_s = round(3 * 3600 + 1.5 * nominal)`, where `nominal` is the nominal time of section 1, counted from the starting segment and `start_c`. `elapsed_s` keeps counting in a pause and a pause never moves the limit, so pausing again and again can't outlast it. Each segment's `longest_hold_s` starts as its `hold_s` in the starting plan. `adjust_hold` adds `max(0, new_hold_s - longest_hold_s)`, then sets `longest_hold_s = max(longest_hold_s, new_hold_s)`, so shortening and lengthening a hold again and again can't extend the limit. Nothing else changes it.
- **Target steps:** send the wanted target, converted and rounded, minus the target in `plan`. Adding up rounded steps drifts.
- `save_changes` raises no event, so `change` stays the same.

### Program and record commands

Web only, no g-code. They take no `expect_change`; `rev` does that job.

| Command | Arguments | Adds to the reply | Refused when |
|---|---|---|---|
| `programs` | | `programs`: `[{id, rev, digest, name, cone, peak_c, nominal_s, segments}]`, where `segments` is a count. `bad`: `[{id, problems}]` | |
| `program_get` | `id` | `program`, with every field, and `digest` beside it | `not_found` "No program 'x'"; `invalid` "This program has problems" |
| `program_save` | `program` | `program` as saved | `invalid` "This program has problems"; `conflict` "Changed somewhere else since you opened it" |
| `program_delete` | `id`, `rev` | | `not_found`; `conflict`, as above |
| `record_notes` | `id` and every notes field (section 6) | `rev` | `not_found` "No firing 42"; `conflict` as above; `bad_request` |
| `record_delete` | `id` | | `not_found`; "This firing is still being recorded" |
| `set_clock` | `unix` | `clock`: the source now in use | `bad_request` "That time can't be right", outside 1.7e9 to 4.1e9 |

The web page calls `set_clock` each time it connects. There is no command for reading history (section 6).

## 5. Events

Examples: `events.json`. Every event has:

`{"event": "hold_started", "change": 52003, "elapsed_s": 21660, "temp_c": 121.2, "setpoint_c": 121.11, "segment": 1}`

`change` is the counter after the event. An event that ends heating carries the values from just before.

| Event | Extra fields | When |
|---|---|---|
| `started` | `program`, `name`, `rev` | A firing begins. `segment` is where |
| `segment_started` | | |
| `hold_started` | | At temperature. Not sent for a zero hold |
| `levelled_off` | `target_c`, `reached_c`, `again` | `again` is true for repeats in one segment, so alert once |
| `adjusted` | `what` (`hold_s` or `target_c`), `old`, `new`, `plan` | `plan` is the whole plan after the change |
| `skipped` | | `segment` is the one left |
| `paused` | | |
| `resumed` | `auto` | `auto`: the 2 h ran out |
| `warning` | `code` (`heatsink`), `heatsink_c` | Once per firing |
| `heating_done` | | The last segment ended |
| `aborted` | `reason` | The values of `ended_by` in the status |
| `faulted` | `code`, `text` | |
| `fault_cleared` | | |
| `cool_enough` | | Cooled to `cool_to_c` |
| `acknowledged` | | |

Before Klipper restarts or shuts down during a firing, the layer aborts it with reason `restart` or `klipper_shutdown`. That event is recorded before the layer lets go (section 7). A crash or power cut leaves no event.

## 6. Records

Files in one folder, served read-only by nginx at `/kiln/records/` with `Cache-Control: no-cache` and compression, so the logbook works with Klipper down. Examples: `records/`. All changes go through the commands above.

| File | Contents |
|---|---|
| `0042.jsonl` | The firing. Only ever added to |
| `0042.notes.json` | What the owner adds. Missing until first saved |
| `index.json` | The logbook list. Can be rebuilt from the others |
| `deleted/` | Deleted firings |

Numbers start at 1, have at least four digits and are never reused.

### `NNNN.jsonl`

One JSON value per line. `t` is seconds since the record began, on the monotonic clock. **Skip a line that doesn't parse:** a power cut can leave half of one.

**Samples** are lists: `[t, temp, setpoint, duty, heatsink]`, one every 10 s. `temp` and `duty` are averages over the 10 s ending at `t`. `temp` is null if there was no good reading, and `setpoint` is null when not heating.

**Events** are objects with `t` and `e`. A core event is written as it is, with `event` renamed to `e` and `t` added. Its `elapsed_s` counts heating time, so it is not `t`. The record adds its own:

| `e` | Fields | Meaning |
|---|---|---|
| `begin` | `v` 1, `id`, `cols`, `sample_s` 10, `program`, `start_segment`, `continues`, `boot`, `mono`, `unix`, `clock_src`, `info` | First line, `t` 0. `program` is the whole program as started; for a manual hold its `id` and `rev` are null. `continues` is the interrupted firing this one follows, or null. `boot` is the Pi's boot id and `mono` the monotonic time. `info` has `release` and `limits` |
| `clock` | `unix`, `src` | The time at `t`, and how we know. A line added after `end`, to date a closed record, also has `started`, the date it gives: `round(unix - t)` |
| `restarted` | `boot`, `mono`, `ended_by` | Recording goes on after a restart. `ended_by` as in `interrupted`, or null if heating was already over |
| `detail` | `dt` 1, `temp`, `duty` | One value a second for up to 120 s, the last at `t`, a whole second. Each is the last reading in the second ending there. Both are null for a second without a tick, and only `temp` for one without a good reading. Written after `faulted` or `aborted` |
| `end` | `why`, `summary`, `started`, `src` | `why`: `cool` (below 60 °C), `restart`, `superseded` or `time_limit` (72 h after heating) |

- **The program as fired** is the `plan` of the last `adjusted`, or else the program in `begin`.
- **`summary`:** `outcome`; `peak`, the hottest sample, and `peak_t`; `heating_s`, the `t` of the event that ended heating, or of the last sample before the `restarted` or `end` line if there was none; `total_s`, the last sample; `on_s`, seconds of full power. Times are whole seconds and are `t` as written in the file.
- **`outcome`** is decided by the first of these and never changes: `heating_done` is `finished`; `faulted` is `fault`; `aborted` is `aborted`, or `interrupted` for the reasons `restart` and `klipper_shutdown`; `restarted` with none of them before it is `interrupted`. If the file has none of these, `end` decides: `why` `restart` (closed at a cold restart) or `superseded` (closed by the next start) is `interrupted`.
- **During `detail`,** a sample and the one-second values for the same 10 s agree: `temp` and `duty` are the averages of the values that aren't null, and `temp` is null if there were none.
- **Gaps:** two samples more than `3 * sample_s` apart (over 30 s) are not joined.

### Dates

Curves never use the wall clock. Sources, worst to best: `unset` < `rtc` < `browser` < `ntp`. The owner's own date, in the notes, beats them all.

1. `begin` and each `restarted` open a session. In each, the last `clock` line of the best rank counts. Its offset is `unix - t`.
2. The firing's date is the offset of the first session whose source isn't `unset`. If there is none, use the first session's and show "date not certain".
3. `t` carries on across a restart. If `boot` changed, the power was off and `t` counts too little. When both sessions have a clock better than `unset`, add `max(0, offset - previous offset + previous shift)` to every `t` in the later one. Otherwise label the gap "at least".

The Python and JavaScript readers must both produce `records_expected.json` from the files in `records/`.

### `NNNN.notes.json`

| Field | Allowed |
|---|---|
| `rev` | As for programs: send the one you opened, 0 the first time |
| `title` | Up to 80 characters |
| `load`, `notes` | Up to 4000 characters each |
| `started` | Unix time, or null for no correction |
| `cones` | Up to 24 of `{shelf, cone, bend}`. `shelf` up to 24 characters. `bend` is the tip as a clock position: `"standing"`, `"1"` to `"6"`, or `"flat"` |
| `exclude` | true to leave this firing out of estimates |

A save replaces the whole file, so send every field.

### `index.json`

`{"v": 1, "records": [...]}`, newest first. Each entry has every one of these:

- `id`, `program`, `name`, `cone`, `continues`
- `outcome`: as in the summary, or `open` while recording, or `unreadable`
- `started`, `clock`: unix time or null, and its source, which can also be `owner`
- `peak`, `peak_t`, `heating_s`, `total_s`, `on_s`: null while `open` or `unreadable`
- `title`, `cones`, `exclude`: from the notes, or `""`, `[]` and `false`

## 7. Inside the module

Klipper loads `kiln/` as `extras.kiln`, so everything in it uses relative imports. `kiln/core/` imports nothing from Klipper and reads no clock.

| Call | Rule |
|---|---|
| `Kiln(limits, change=0, fault=None)` | The layer passes the random starting `change`, and an uncleared fault from its state file |
| `tick(now, temp_c, heatsink_c)` | Once a second. `temp_c` is `None` unless a good reading arrived since the last tick, so the 5 s count from the last real one; exactly 0.0 counts as none |
| `drain_events()` → events | Everything that has happened since the last call, oldest first, each event once. Ticks, commands and `fault` only add to this list |
| `outputs()` → `target_c`, `contactor` | The only place power is decided. Applied after every tick and command |
| `status()` | The keys under "The firing" |
| `start(program, segment)`, `abort(reason)` and so on | Raise `Refused(text)` |
| `fault(code, text)` | For the layer's own faults. The first cause is kept |

**Events are never left for the next tick,** which may not come. The layer calls `drain_events()` straight after every tick, command and `fault`, and gives each event to the recorder and the status list before doing anything else. Two moments need care:

- **Start:** drain into the old record, call `start` or `manual`, and if it is accepted call `recorder.begin(...)`, then drain again. So a stop followed at once by a start puts `aborted` in the old record and `started` in the new one.
- **Restart or shutdown:** `abort(reason)`, drain, and give the events to the recorder before the handler returns.

| Recorder call | Rule |
|---|---|
| `begin(mono, program, start_segment, info, continues)` → id | After the old firing's events and before the `started` event are passed on |
| `event(mono, event)`, `tick(mono, temp_c, setpoint_c, duty, heatsink_c)` | Every event, and every second |
| `interrupted()`, `status()` | The two status objects above |

No recorder call raises, blocks or returns anything a firing depends on.
