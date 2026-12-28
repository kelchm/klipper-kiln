import { curve, degrees, duration, rate, schedule } from "./curve.js";
import { number, readFile } from "./record.js";
import {
  bold,
  card,
  cone,
  div,
  el,
  legend,
  notice,
  row,
  small,
  stack,
  stat,
  steps,
  tile,
  title,
} from "./ui.js";

function phase(k) {
  if (k.state === "fault") return "Fault";
  if (k.state === "idle") return "Idle";
  if (k.paused) return "Paused";
  if (k.waiting) return "Waiting for the kiln";
  if (k.state === "hold") return "Holding";
  if (k.state === "ramp") return k.cooling_ramp ? "Controlled cooling" : "Climbing";
  if (k.outcome === "aborted") return "Stopped";
  return k.state === "complete" ? "Complete" : "Cooling";
}

export function warnings({ stale, kiln: k, live, age }) {
  if (stale)
    return [
      notice(
        "Stale · Current status unknown",
        (k?.fault ? `Last known fault · ${Math.max(0, Math.floor(age))}s ago · ${k.fault.text}\n` : "") +
          "Check the kiln. Use its front button to stop.",
        true,
      ),
    ];
  const items = [];
  if (k.fault)
    items.push(
      notice(
        "Fault · " + k.fault.text,
        "Heat commanded off. Check the kiln before clearing the fault.",
        true,
      ),
    );
  if (k.interrupted) {
    const i = k.interrupted;
    items.push(
      notice(
        "Interrupted · " + i.name,
        `Stopped at step ${i.segment} after ${duration(i.elapsed_s)}. Heat stays off. Nothing resumes automatically.`,
      ),
    );
  }
  if (!live)
    items.push(
      notice("Chamber reading unavailable", k.sensor.problem ?? "Check the thermocouple at the kiln."),
    );
  if (k.levelled_off_c != null)
    items.push(
      notice(
        "Levelled off at " + degrees(k.levelled_off_c),
        "Couldn’t reach " +
          degrees(k.plan[k.segment - 1].target_c) +
          ". The firing continues at the lower target.",
      ),
    );
  if (k.heatsink_warn)
    items.push(notice("Heatsink warning", degrees(k.heatsink_c) + " · Check the kiln."));
  if (k.record.error) items.push(notice("Recording problem", k.record.error));
  return items;
}

function detail(k) {
  const step = k.plan[k.segment - 1];
  if (k.paused) return "Resumes in " + duration(k.pause_left_s) + " · Hold clock stopped";
  if (k.waiting)
    return k.state === "hold"
      ? "Hold clock waiting for temperature"
      : "Setpoint held at " + degrees(k.setpoint_c);
  if (k.state === "hold") return duration(k.hold_left_s) + " left at temperature";
  if (k.state === "ramp")
    return (
      rate(step) + " to " + degrees(step.target_c) + (k.cooling_ramp ? " · Heat can still come on" : "")
    );
  if (k.state === "cooling")
    return (
      (k.ended_by ? "Stopped by " + k.ended_by + " · " : "") +
      "Cooling naturally to " +
      degrees(k.cool_to_c)
    );
  if (k.state === "complete") return "Reached the " + degrees(k.cool_to_c) + " cooling threshold";
  return "";
}
function remaining(k) {
  if (k.paused || k.waiting) return "—";
  const step = k.plan[k.segment - 1];
  const target = k.levelled_off_c ?? step.target_c;
  const ramp =
    k.state === "ramp" ? (Math.abs(target - k.setpoint_c) * 3600) / (step.rate_c_per_h ?? 200) : 0;
  return "~" + duration(ramp + k.hold_left_s + schedule(k.plan, target, k.segment + 1).total);
}

// Use actual samples, never the nominal schedule, to fill in time before the
// page opened. Keep a short tail while the recorder flushes its next samples.
class Trace {
  samples = [];
  tail = [];
  nextRead = 0;
  update(k, temp) {
    const id = k.record.id;
    if (id != null && !this.loading && performance.now() >= this.nextRead) {
      this.loading = true;
      readFile(number(id) + ".jsonl")
        .then((data) => {
          if (data.head?.id === id) {
            this.samples = data.samples;
            this.error = false;
          }
        })
        .catch(() => {
          this.error = true;
        })
        .finally(() => {
          this.loading = false;
          this.nextRead = performance.now() + 30000;
        });
    }
    const heating = k.state === "ramp" || k.state === "hold";
    const last = this.samples.at(-1)?.[0] ?? 0;
    // elapsed_s freezes at heat off. A record can continue for hours.
    if (heating) this.off = null;
    else if (!this.off || last > this.off.t + k.tick_mono_s - this.off.tick)
      this.off = { tick: k.tick_mono_s, t: Math.max(k.elapsed_s, last) };
    const t = heating ? k.elapsed_s : Math.max(last, this.off.t + k.tick_mono_s - this.off.tick);
    const current = temp == null ? null : [t, temp];
    this.tail = this.tail.filter((p) => p[0] > last && p[0] < t);
    const measured = this.samples.concat(this.tail);
    if (last < t || !measured.length) measured.push([t, temp]);
    if (!this.tail.length || t - this.tail.at(-1)[0] >= 10) this.tail.push([t, temp]);
    if (this.tail.length > 1000) this.tail.shift();
    return { measured, current };
  }
}

export function nowView(root, controls, go) {
  let trace, key, previous, buttons, buttonKey, lastPanel, history;
  return (state) => {
    const { stale, kiln: k, live, temp } = state;
    const intent = [stale, live, k?.boot_id, k?.change, k?.changed, k?.actions, controls.busy].join("/");
    if (intent !== buttonKey) {
      buttons = controls.buttons(state, () => go("programs"));
      buttonKey = intent;
    }
    if (
      previous &&
      previous.kiln === k &&
      previous.stale === stale &&
      previous.live === live &&
      root.contains(buttons)
    )
      return;
    previous = state;
    if (stale) {
      root.replaceChildren(title("Status unknown", "Waiting for fresh data"), buttons);
      return;
    }
    const heating = ["ramp", "hold"].includes(k.state);
    const name = k.state === "idle" ? "Idle" : (k.name ?? phase(k));
    const sub = [k.name ? cone(k) : "", k.record.id == null ? "" : "Firing " + number(k.record.id)]
      .filter(Boolean)
      .join(" · ");
    const banner = title(name, sub);
    const status = phase(k) + (heating ? ` · ${k.segment} of ${k.plan.length}` : "");
    const numberText = degrees(temp).replace("°F", "");
    const hero = row(
      div(
        "",
        div(k.cooling_ramp || k.state === "cooling" ? "badge cool" : "badge heat", status),
        div("number", numberText, temp != null ? el("span", "unit", "°F") : null),
      ),
      div(
        "eta",
        small(heating ? "Until heat off" : "Heat"),
        bold(heating ? remaining(k) : k.fault ? "Off requested" : "Off"),
      ),
    );
    const main = div("", hero, small(detail(k)));
    const side = stack();
    if (k.plan.length && k.state !== "idle") {
      const run = [k.boot_id, k.program, k.start_c, k.start_segment].join("/");
      const started = k.events.findLast((e) => e.event === "started")?.change;
      if (
        run !== key ||
        (k.record.id != null && trace.id !== k.record.id) ||
        (started != null && trace.started !== started) ||
        k.elapsed_s < trace.elapsed
      ) {
        key = run;
        trace = new Trace();
        trace.id = k.record.id;
        trace.started = started;
      }
      trace.elapsed = k.elapsed_s;
      const plan = schedule(k.plan, k.start_c, k.start_segment);
      const { measured, current } = trace.update(k, temp);
      main.append(
        div(
          "stats",
          stat("Setpoint", degrees(k.setpoint_c)),
          stat("Power", Math.round(k.duty * 100) + "%"),
          stat("Peak", degrees(k.peak_c)),
        ),
        row(bold(duration(k.elapsed_s) + (heating ? " elapsed" : " heating")), legend()),
        curve(plan, measured, current),
      );
      if (trace.error) main.append(small("Recorded trace unavailable. Showing local samples."));
      const currentStep = heating ? k.segment : k.state === "cooling" ? "cooling" : null;
      side.append(
        card(
          row(el("h2", "", "Firing plan"), small(degrees(plan.peak) + " peak")),
          steps(k.plan, k.cool_to_c, currentStep, k.start_segment),
        ),
      );
      for (const s of k.short)
        if (s.segment !== k.segment || k.levelled_off_c == null)
          side.prepend(
            notice(
              "Levelled off · Step " + s.segment,
              "Reached " + degrees(s.reached_c) + " of " + degrees(s.wanted_c) + ".",
            ),
          );
    } else {
      key = null;
      const historyKey = [k.boot_id, k.change, k.record.id].join(":");
      if (history !== historyKey) {
        history = historyKey;
        lastPanel = card(el("h2", "", "Last firing"));
        const panel = lastPanel;
        readFile("index.json")
          .then(({ records }) => {
            const last = records[0];
            panel.append(
              div(
                "spacer",
                last
                  ? tile(
                      last.title || last.name,
                      last.outcome + " · " + degrees(last.peak) + " peak",
                      () => go("logbook"),
                    )
                  : small("No firings yet."),
              ),
            );
          })
          .catch(() => panel.append(small("Logbook unavailable.")));
      }
      side.append(lastPanel);
    }
    // Keep the buttons in place across ticks so focus and a tap in progress survive.
    if (root.contains(buttons) && root.querySelector(".columns")) {
      const columns = root.querySelector(".columns");
      columns.firstChild.firstChild.replaceWith(main);
      columns.lastChild.replaceWith(side);
      root.firstChild.replaceWith(banner);
    } else {
      root.replaceChildren(
        banner,
        div("columns", card(main, div(heating ? "now-actions running" : "now-actions", buttons)), side),
      );
    }
  };
}
