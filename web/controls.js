import { celsius, delta, degrees, duration, fahrenheit, rate, schedule } from "./curve.js";
import { unknown } from "./link.js";
import { decimal } from "./programs.js";
import {
  actions,
  bold,
  button,
  check,
  div,
  el,
  field,
  numeric,
  segmentDirection,
  select,
  small,
  stack,
} from "./ui.js";

export function controls(link, report, goNow) {
  const dialog = document.querySelector("dialog");
  let sheet,
    pending = false,
    stopping = false,
    uncertain = false;
  const close = () => {
    dialog.close();
    dialog.replaceChildren();
    sheet = null;
  };
  function reset() {
    close();
    uncertain = false;
  }
  dialog.oncancel = close;
  const cancel = () => button("Cancel", close);
  function show(name, body, kind = "ordinary", update) {
    const heading = el("h2", "", name);
    heading.id = "heading";
    sheet = { kind, shown: link.view().kiln, update };
    dialog.replaceChildren(stack(heading, body));
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
  }
  function confirm(name, message, label, action, kind) {
    const submit = button(
      label,
      async () => {
        close();
        try {
          await action();
        } catch (e) {
          report(e.message);
        }
      },
      "red",
    );
    show(name, stack(el("p", "", message), actions(cancel(), submit)), kind);
  }
  function refresh(state) {
    if (!sheet) return;
    const { kind, shown, update } = sheet;
    if (kind === "abort") {
      if (
        !state.stale &&
        ((shown && shown.record.id !== state.kiln.record.id) ||
          (!state.kiln.actions.includes("abort") && !pending && !uncertain))
      )
        close();
      else if (!state.stale && !shown) sheet.shown = state.kiln;
      return;
    }
    if (
      state.stale ||
      state.kiln.change !== shown?.change ||
      state.kiln.actions.join() !== shown.actions.join() ||
      (kind === "start" && !state.live)
    )
      close();
    else update?.(state);
  }
  async function fire(name, shown, params = {}) {
    const stop = name === "abort";
    if (stop ? stopping : pending) return;
    if (stop) stopping = true;
    else pending = true;
    close();
    goNow();
    try {
      await link.command(name, params, shown);
      uncertain = false;
    } catch (e) {
      if (e.message === unknown) uncertain = true;
      report(
        e.message + (stop ? " Use the kiln’s front button if you cannot confirm heat is off." : ""),
      );
    } finally {
      if (stop) stopping = false;
      else pending = false;
      link.paint();
    }
  }
  function stop() {
    const { kiln, stale } = link.view();
    const name = stale || !kiln?.actions.includes("abort") ? "The current firing" : kiln.name;
    confirm(
      "Stop firing?",
      name +
        " will end and heat will turn off. You can’t resume this firing. " +
        "If unreachable, use the kiln’s front button.",
      "Stop firing",
      () => fire("abort"),
      "abort",
    );
  }
  function startForm(name, content, validate, submit) {
    const { kiln, live } = link.view();
    if (!live || pending || stopping) return;
    const agreed = check("I checked the kiln, load and starting step in person");
    const chamber = bold(""),
      summary = div("");
    const start = button(
      "Start firing",
      () => {
        const state = link.view();
        if (agreed.box.checked && state.live && validate(state.temp, summary)) submit(kiln);
      },
      "primary",
    );
    function update(state) {
      chamber.textContent = "Chamber now " + degrees(state.temp);
      const valid = validate(state.temp, summary);
      agreed.box.disabled = !valid;
      if (!valid) agreed.box.checked = false;
      start.disabled = !valid || !agreed.box.checked;
    }
    content.oninput = () => {
      agreed.box.checked = false;
      update(link.view());
    };
    agreed.box.onchange = () => update(link.view());
    show(
      name,
      stack(chamber, content, summary, agreed.label, actions(cancel(), start)),
      "start",
      update,
    );
    update(link.view());
  }
  function review(p, digest) {
    if (!link.view().kiln?.actions.includes("start")) return;
    const first = select(
      p.segments.map((s, i) => [i + 1, `${i + 1} · ${degrees(s.target_c)} ${s.label}`]),
      1,
    );
    startForm(
      "Review start",
      stack(bold(p.name + (p.cone ? " · Cone " + p.cone : "")), field("Start from step", first)),
      (temp, summary) => {
        const n = Number(first.value),
          step = p.segments[n - 1],
          plan = schedule(p.segments, temp, n);
        summary.replaceChildren(
          bold(degrees(plan.peak) + " peak · " + duration(plan.total) + " to heat off"),
          small(
            segmentDirection(step, p.segments[n - 2]?.target_c) +
              " to " +
              degrees(step.target_c) +
              " · " +
              rate(step) +
              " · Hold " +
              duration(step.hold_s),
          ),
          small("Nominal time · Natural cooling adds time"),
        );
        if (n > 1)
          summary.append(
            div(
              "error",
              "Skips " + (n === 2 ? "step 1" : "steps 1–" + (n - 1)) + ". This starts a new firing.",
            ),
          );
        return true;
      },
      (k) => fire("start", k, { program: p.id, segment: Number(first.value), rev: p.rev, digest }),
    );
  }
  function manual(k) {
    const l = k.limits,
      target = numeric(),
      hold = numeric(l.manual_hold_s / 60);
    const params = () => ({
      target_c: celsius(decimal(target.value)),
      hold_s: Math.round(decimal(hold.value) * 60),
    });
    startForm(
      "Manual hold",
      stack(field("Target °F", target), field("Hold minutes", hold)),
      (temp, summary) => {
        const p = params();
        const ok =
          p.target_c >= l.min_target_c &&
          p.target_c <= l.max_target_c &&
          p.hold_s >= 1 &&
          p.hold_s <= l.max_hold_s;
        summary.textContent = ok
          ? "Full speed to " + degrees(p.target_c) + " · Hold " + duration(p.hold_s)
          : `Enter ${degrees(l.min_target_c)} to ${degrees(l.max_target_c)} and a hold of 1 second to ${duration(l.max_hold_s)}.`;
        return ok;
      },
      (shown) => fire("manual", shown, params()),
    );
  }
  function adjust(k) {
    const step = k.plan[k.segment - 1];
    const body = stack(
      bold(`Step ${k.segment} · ${degrees(step.target_c)} · Hold ${duration(step.hold_s)}`),
      small("Changes apply to this firing until you save them to the program."),
    );
    const can = (action) => k.actions.includes(action);
    if (can("adjust_hold")) {
      const quick = actions(
        ...[5, 10, 15].map((m) => {
          const b = button("+" + m + " min", () => fire("adjust_hold", k, { delta_s: m * 60 }));
          b.disabled = step.hold_s + m * 60 > k.limits.max_hold_s;
          return b;
        }),
      );
      const minutes = numeric(),
        result = small("");
      const amount = () => Math.round(decimal(minutes.value) * 60);
      const plus = button("Add", () => fire("adjust_hold", k, { delta_s: amount() }));
      const minus = button("Subtract", () => fire("adjust_hold", k, { delta_s: -amount() }));
      minutes.oninput = () => {
        const n = amount();
        plus.disabled = !(n > 0 && step.hold_s + n <= k.limits.max_hold_s);
        minus.disabled = !(n > 0 && n <= step.hold_s);
        result.textContent = [
          plus.disabled ? "" : "Add → " + duration(step.hold_s + n),
          minus.disabled ? "" : "Subtract → " + duration(step.hold_s - n),
        ]
          .filter(Boolean)
          .join(" · ");
      };
      minutes.oninput();
      body.append(quick, field("Custom hold change · minutes", minutes), actions(minus, plus), result);
    }
    if (can("adjust_target") && k.target_range_c) {
      const [low, high] = k.target_range_c;
      const target = numeric(fahrenheit(step.target_c));
      const apply = button("Set target", () =>
        fire("adjust_target", k, { delta_c: delta(decimal(target.value), step.target_c) }),
      );
      target.oninput = () => {
        const c = celsius(decimal(target.value));
        apply.disabled = !(c >= low && c <= high && c !== step.target_c);
      };
      target.oninput();
      const range = degrees(low, Math.ceil) + " to " + degrees(high, Math.floor);
      body.append(field("New target · " + range, target), apply);
    }
    if (can("pause"))
      body.append(
        button("Pause", () => fire("pause", k)),
        small("Resumes automatically after " + duration(k.limits.pause_max_s) + "."),
      );
    if (can("resume")) body.append(button("Resume", () => fire("resume", k)));
    if (can("skip"))
      body.append(
        button("Skip step", () =>
          confirm(
            "Skip step " + k.segment + "?",
            k.segment === k.plan.length
              ? "This is the last step. Heat will turn off."
              : "Move on to step " + (k.segment + 1) + " now.",
            "Skip step",
            () => fire("skip", k),
          ),
        ),
      );
    if (can("save_changes") && k.changed) body.append(saveChanges(k));
    body.classList.add("adjust");
    const footer = actions(cancel(), can("abort") ? button("Stop firing", stop, "danger") : null);
    show("Adjust this firing", stack(body, footer));
  }
  const saveChanges = (k) => button("Save changes to program", () => fire("save_changes", k));
  function buttons({ stale, live, kiln: k }, choose) {
    const group = stack(),
      can = (name) => !stale && k.actions.includes(name);
    if (pending) group.append(small("Waiting for the kiln…"));
    const controls = actions();
    if (!pending && !stopping && !stale) {
      if (can("start") && live) controls.append(button("Choose a program", choose, "primary"));
      if (can("manual") && live) controls.append(button("Manual hold", () => manual(k)));
      if (can("clear_fault"))
        controls.append(button("Clear fault", () => fire("clear_fault", k), "primary"));
      if (can("acknowledge")) controls.append(button("Acknowledge", () => fire("acknowledge", k)));
      if (["pause", "resume", "adjust_hold", "adjust_target", "skip"].some(can))
        controls.append(button("Adjust", () => adjust(k), "primary"));
      else if (can("save_changes") && k.changed) controls.append(saveChanges(k));
    }
    if (stale || can("abort") || pending || uncertain) {
      const b = button(stopping ? "Stopping…" : "Stop firing", stop, "danger");
      b.disabled = stopping;
      controls.append(b);
    }
    if (controls.childElementCount) group.append(controls);
    return group;
  }
  return {
    refresh,
    close,
    reset,
    buttons,
    confirm,
    review,
    get busy() {
      return [pending, stopping, uncertain].join("/");
    },
  };
}
