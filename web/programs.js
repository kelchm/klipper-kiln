import { celsius, curve, degrees, duration, fahrenheit, rateC, rateF, schedule } from "./curve.js";
import {
  actions,
  bold,
  button,
  card,
  check,
  cone,
  cones,
  div,
  el,
  field,
  input,
  notice,
  numeric,
  row,
  select,
  small,
  stack,
  steps,
  tile,
  title,
} from "./ui.js";

export function decimal(value) {
  return /^\d+(\.\d+)?$/.test(value) ? Number(value) : NaN;
}
export function canonical(text, original, display, convert) {
  return original != null && text === String(display(original)) ? original : convert(decimal(text));
}
const minutes = (s) => Number((s / 60).toFixed(3));
const seconds = (m) => Math.round(m * 60);
const between = (n, lo, hi) => Number.isFinite(n) && n >= lo && n <= hi;

export async function programs(ctx) {
  const { root, link } = ctx;
  const pane = stack();
  root.replaceChildren(pane);
  const reload = () => programs(ctx);
  let selected;
  const open = async (id) => {
    selected = id;
    try {
      const { program, digest } = await link.command("program_get", { id });
      if (!pane.isConnected || selected !== id) return;
      const plan = schedule(program.segments);
      pane.replaceChildren(
        row(
          button("‹ Programs", reload, "link"),
          button("Edit program", () => edit(ctx, program), "connected"),
        ),
        title(program.name, cone(program) + " · " + degrees(plan.peak) + " peak"),
        div(
          "columns",
          card(
            row(bold(duration(plan.total) + " to heat off"), small("From 68°F")),
            curve(plan),
            button("Review start", () => ctx.review(program, digest), "primary wide review"),
            el("p", "prose spacer", program.notes),
          ),
          card(el("h2", "", "Program steps"), steps(program.segments, program.cool_to_c)),
        ),
        button(
          "Delete program",
          () =>
            ctx.confirm(
              "Delete " + program.name + "?",
              "This removes the saved program. A firing in progress keeps its copy.",
              "Delete program",
              async () => {
                await link.command("program_delete", { id, rev: program.rev });
                if (pane.isConnected) reload();
              },
            ),
          "link remove connected",
        ),
      );
    } catch (e) {
      ctx.report(e.message);
    }
  };
  pane.append(
    title(
      "Programs",
      "Saved on the kiln",
      button("+ New", () => edit(ctx), "primary connected"),
    ),
  );
  if (link.view().stale) {
    pane.append(small("Reconnect to load programs."));
    root.dataset.reload = "true";
    return;
  }
  try {
    const result = await link.command("programs");
    for (const p of result.programs)
      pane.append(
        tile(
          p.name,
          [cone(p), degrees(p.peak_c) + " peak", duration(p.nominal_s), p.segments + " steps"].join(
            " · ",
          ),
          () => open(p.id),
        ),
      );
    for (const p of result.bad) pane.append(notice(p.id + ".json", p.problems.join("\n"), true));
    pane.append(
      small("From 68°F to heat off · Full speed estimated at 360°F/h · Natural cooling adds time"),
      button("Refresh programs", reload, "link connected"),
    );
  } catch (e) {
    pane.append(notice("Programs unavailable", e.message), button("Reload", reload));
  }
}

function stepEditor(original, remove) {
  const full = check("Full speed", original?.rate_c_per_h === null);
  const rate = numeric(original?.rate_c_per_h != null ? rateF(original.rate_c_per_h) : "");
  const target = numeric(original ? fahrenheit(original.target_c) : "");
  const hold = numeric(minutes(original?.hold_s ?? 0));
  const label = input(original?.label ?? "");
  const heading = bold(""),
    error = div("error"),
    help = small("");
  const node = div(
    "card stack",
    row(
      heading,
      button("Remove", () => remove(node), "link remove"),
    ),
    div("fields", field("Rate °F/h", rate), field("To °F", target), field("Hold min", hold)),
    full.label,
    field("Step label", label),
    help,
    error,
  );
  function read(i, previous, limits) {
    rate.disabled = full.box.checked;
    const step = {
      rate_c_per_h: full.box.checked
        ? null
        : canonical(rate.value, original?.rate_c_per_h, rateF, rateC),
      target_c: canonical(target.value, original?.target_c, fahrenheit, celsius),
      hold_s: canonical(hold.value, original?.hold_s, minutes, seconds),
      label: label.value,
    };
    const problems = [];
    const {
      min_rate_c_per_h: low,
      max_rate_c_per_h: high,
      min_target_c: min,
      max_target_c: max,
      max_hold_s: maxHold,
    } = limits;
    if (!full.box.checked && !between(step.rate_c_per_h, low, high))
      problems.push(`Enter a rate of ${rateF(low)}–${rateF(high)}°F/h or choose Full speed.`);
    if (!between(step.target_c, min, max))
      problems.push(`Enter a target of ${degrees(min)} to ${degrees(max)}.`);
    if (!between(step.hold_s, 0, maxHold)) problems.push(`Hold must be 0–${maxHold / 60} minutes.`);
    if ([...label.value].length > 60) problems.push("Use up to 60 characters for the step label.");
    error.textContent = problems.join("\n");
    const cool = i > 0 && step.target_c < previous;
    heading.textContent = `${i + 1} · ${cool ? "Cool" : "Heat"}`;
    help.textContent =
      problems.length || !Number.isFinite(previous)
        ? ""
        : (cool ? "Cool" : "Heat") +
          " to " +
          degrees(step.target_c) +
          (step.hold_s ? ", then hold " + duration(step.hold_s) : "") +
          " · " +
          duration(schedule([step], previous).total);
    return step;
  }
  return { node, read, error, target };
}

function edit(ctx, p) {
  const { link, root } = ctx;
  const { kiln, stale } = link.view();
  if (stale) return;
  const limits = kiln.limits;
  const name = input(p?.name),
    id = input(p?.id),
    notes = input(p?.notes, "textarea");
  const goal = select([["", "None"], ...cones], p?.cone ?? "");
  const cool = numeric(p?.cool_to_c != null ? fahrenheit(p.cool_to_c) : "");
  cool.placeholder = "212";
  id.readOnly = !!p;
  let auto = !p,
    saving = false,
    removed;
  id.oninput = () => {
    auto = false;
  };
  name.oninput = () => {
    if (auto)
      id.value = name.value
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "_")
        .replace(/^_+/, "")
        .slice(0, 32);
  };
  const rows = [],
    list = stack(),
    error = div("error"),
    problems = div("error"),
    graph = div(""),
    summary = bold(""),
    peak = small("");
  const undo = button(
    "Undo removal",
    () => {
      rows.splice(removed.index, 0, removed.entry);
      removed = null;
      rebuild();
    },
    "link",
  );
  function remove(node) {
    const index = rows.findIndex((r) => r.node === node);
    removed = { index, entry: rows.splice(index, 1)[0] };
    rebuild();
  }
  const add = button("+ Add step", () => {
    const entry = stepEditor(null, remove);
    rows.push(entry);
    rebuild();
    entry.target.focus();
  });
  function rebuild() {
    list.replaceChildren(...rows.map((r) => r.node));
    add.disabled = rows.length >= limits.max_segments;
    undo.hidden = !removed || add.disabled;
    validate();
  }
  const save = button(
    "Save",
    async () => {
      const program = validate();
      if (!program || saving) return;
      saving = save.disabled = true;
      try {
        await link.command("program_save", { program });
        if (list.isConnected) {
          ctx.saved("Program saved. Any running firing keeps its own copy.");
          programs(ctx);
        }
      } catch (e) {
        problems.textContent = e.message;
        saving = false;
        validate();
      }
    },
    "primary connected",
  );
  const cancel = () =>
    ctx.confirm("Discard this draft?", "Unsaved changes will be lost.", "Discard", () => programs(ctx));
  const editor = div(
    "editor",
    div(
      "card preview",
      row(summary, save),
      graph,
      row(peak, button("Cancel", cancel, "link")),
      error,
      problems,
    ),
    stack(
      div(
        "card stack",
        el("h2", "", p ? "Edit program" : "New program"),
        div("split", field("Name", name), field("Cone", goal)),
        field("File ID", id),
        field("Program notes", notes),
      ),
      list,
      actions(add, undo),
      div(
        "card stack",
        bold("Then cool naturally"),
        small("Heat off · No time included for natural cooling"),
        field("Complete at °F (optional)", cool),
      ),
    ),
  );
  root.replaceChildren(editor);
  function validate() {
    const issues = [];
    if (!/^[a-z0-9][a-z0-9_]{0,31}$/.test(id.value))
      issues.push(
        "Use 1–32 lowercase letters, digits or underscores for the ID. Start with a letter or digit.",
      );
    if (!name.value.trim() || [...name.value].length > 24 || /\p{C}/u.test(name.value))
      issues.push("Give the program a name of 1–24 printable characters.");
    if ([...notes.value].length > 4000) issues.push("Use up to 4,000 characters for notes.");
    const cool_to_c =
      cool.value === "" ? null : canonical(cool.value, p?.cool_to_c, fahrenheit, celsius);
    if (cool_to_c !== null && !between(cool_to_c, 20, 300))
      issues.push("Cooling threshold must be 68–572°F.");
    let previous = 20;
    const segments = rows.map((entry, i) => {
      const step = entry.read(i, previous, limits);
      previous = step.target_c;
      return step;
    });
    if (!rows.length || rows.length > limits.max_segments)
      issues.push("Use 1–" + limits.max_segments + " steps.");
    const valid = rows.length && !rows.some((r) => r.error.textContent);
    if (!valid && rows.length) issues.push("Check the highlighted steps.");
    const plan = valid ? schedule(segments) : null;
    if (plan?.total > limits.max_program_s)
      issues.push("Longer than " + limits.max_program_s / 3600 + " hours.");
    graph.replaceChildren(...(plan ? [curve(plan)] : []));
    summary.textContent = plan ? duration(plan.total) + " to heat off" : "Check steps";
    peak.textContent = plan ? degrees(plan.peak) + " peak · From 68°F" : "Preview unavailable";
    error.textContent = issues.join("\n");
    save.disabled = saving || !!issues.length;
    if (!issues.length)
      return {
        format: 1,
        id: id.value,
        rev: p?.rev ?? 0,
        name: name.value,
        cone: goal.value || null,
        notes: notes.value,
        cool_to_c,
        segments,
      };
  }
  editor.oninput = () => {
    problems.textContent = "";
    validate();
  };
  for (const step of p?.segments ?? [null]) rows.push(stepEditor(step, remove));
  rebuild();
  window.scrollTo(0, 0);
}
