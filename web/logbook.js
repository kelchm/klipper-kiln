import { curve, degrees, duration, schedule } from "./curve.js";
import { number, readFile } from "./record.js";
import {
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
  legend,
  notice,
  row,
  select,
  small,
  stack,
  stat,
  steps,
  tile,
  title,
} from "./ui.js";

function date(started, clock) {
  if (started == null) return "Date unknown";
  return (
    new Date(started * 1000).toLocaleDateString(undefined, { dateStyle: "medium" }) +
    (clock === "unset" ? " · date not certain" : "")
  );
}
function summary(r) {
  return [
    date(r.started, r.clock),
    "Firing " + number(r.id),
    r.outcome,
    degrees(r.peak) + " peak",
    duration(r.total_s),
  ].join(" · ");
}
export async function logbook(ctx) {
  ctx.root.dataset.list = "true";
  const pane = stack();
  ctx.root.replaceChildren(pane);
  pane.append(
    title(
      "Logbook",
      "Past firings and witness cones",
      button("Refresh", () => logbook(ctx), "link"),
    ),
  );
  try {
    const { records } = await readFile("index.json");
    if (!records.length) pane.append(small("No firings recorded yet."));
    for (const r of records)
      pane.append(tile(r.title || r.name || "Unreadable firing", summary(r), () => open(ctx, r)));
  } catch (e) {
    pane.append(notice("Logbook unavailable", e.message));
  }
}

function eventText(e) {
  switch (e.e) {
    case "adjusted": {
      const format = e.what === "hold_s" ? duration : degrees;
      return (
        (e.what === "hold_s" ? "Hold" : "Target") +
        " changed from " +
        format(e.old) +
        " to " +
        format(e.new)
      );
    }
    case "warning":
      return "Heatsink warning · " + degrees(e.heatsink_c);
    case "faulted":
      return "Fault · " + e.text;
    case "aborted":
      return "Stopped · " + e.reason;
    case "levelled_off":
      return "Levelled off at " + degrees(e.reached_c) + " · Wanted " + degrees(e.target_c);
    case "restarted":
      return (
        "Restarted" +
        (e.ended_by ? " · " + e.ended_by : "") +
        (e.atLeast ? " · Gap duration unknown" : "")
      );
    case "resumed":
      return e.auto ? "Resumed automatically" : "Resumed";
    case "end":
      return "Recording ended · " + e.why;
    default:
      return e.e.replaceAll("_", " ");
  }
}
function timeline(record) {
  const list = el("ol", "events");
  for (const e of record.events) {
    if (["begin", "clock", "detail"].includes(e.e) || !e.e) continue;
    const time = [
      e.atLeast ? "At least" : "",
      duration(e.t),
      e.segment ? "· Step " + e.segment : "",
      e.temp_c != null ? "· " + degrees(e.temp_c) : "",
    ]
      .filter(Boolean)
      .join(" ");
    list.append(el("li", "", eventText(e), small(time)));
  }
  return list;
}

function csv(id, samples) {
  const rows = [
    "elapsed_s,temp_c,setpoint_c,duty,heatsink_c",
    ...samples.map((sample) =>
      sample
        .slice(0, 5)
        .map((n) => (Number.isFinite(n) ? n : ""))
        .join(","),
    ),
  ];
  const a = el("a");
  a.download = number(id) + ".csv";
  a.href = URL.createObjectURL(new Blob([rows.join("\r\n")], { type: "text/csv" }));
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

async function open(ctx, r) {
  delete ctx.root.dataset.list;
  const back = () => logbook(ctx);
  const pane = stack(button("‹ Logbook", back, "link"));
  ctx.root.replaceChildren(pane);
  const file = number(r.id);
  window.scrollTo(0, 0);
  try {
    const data = await readFile(file + ".jsonl");
    if (!data.head) throw new Error("Missing beginning of record.");
    const { program, start_segment } = data.head;
    const start = data.events.find((e) => e.e === "started")?.temp_c ?? data.samples[0]?.[1] ?? 20;
    const chart = card(
      row(bold("Firing " + file), legend()),
      curve(schedule(data.plan, start, start_segment), data.samples),
      div(
        "stats",
        stat("Peak", degrees(r.peak)),
        stat("Heating", duration(r.heating_s)),
        stat("Elapsed", duration(r.total_s)),
      ),
      ...data.gaps.map(([from, to]) => {
        const uncertain = data.events.some((e) => e.atLeast && e.t >= from && e.t <= to);
        return small(
          "Gap · " + (uncertain ? "at least " : "") + duration(to - from) + " after " + duration(from),
        );
      }),
      data.bad ? small("Skipped incomplete lines · " + data.bad) : null,
      el(
        "details",
        "",
        el("summary", "", "Program as fired"),
        bold(program.name + " · " + cone(program)),
        steps(data.plan, program.cool_to_c, null, start_segment),
        el("p", "prose", program.notes),
      ),
      el("details", "", el("summary", "", "Events"), timeline(data)),
      button("Export CSV", () => csv(r.id, data.samples), "link"),
    );
    const notes = stack();
    pane.append(title(r.title || program.name, summary(r)), div("columns", chart, notes));
    try {
      const stored = await readFile(file + ".notes.json");
      notes.append(observations(ctx, r, stored ?? { rev: 0, cones: [], exclude: false }));
    } catch (e) {
      notes.append(notice("Notes unavailable", e.message));
    }
  } catch (e) {
    pane.append(notice("Cannot read firing", e.message));
  }
  if (r.outcome !== "open")
    pane.append(
      button(
        "Delete firing",
        () =>
          ctx.confirm(
            "Delete firing " + file + "?",
            "This removes the record and its notes from the logbook.",
            "Delete firing",
            async () => {
              await ctx.link.command("record_delete", { id: r.id });
              if (pane.isConnected) back();
            },
          ),
        "link remove connected",
      ),
    );
}

function localTime(unix) {
  if (unix == null) return "";
  const d = new Date(unix * 1000);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
}
function observations(ctx, r, stored) {
  const name = input(stored.title),
    load = input(stored.load, "textarea"),
    notes = input(stored.notes, "textarea");
  const started = input(localTime(stored.started), "datetime-local");
  started.step = 1;
  const exclude = check("Exclude from estimates", stored.exclude);
  const rows = stack(),
    witnesses = new Map(),
    error = div("error");
  const add = button("+ Witness cone", () => append());
  function append(w = { shelf: "", cone: "6", bend: "standing" }) {
    const shelf = input(w.shelf),
      goal = select(cones, w.cone);
    const bend = select(
      [
        ["standing", "Standing"],
        ...["1", "2", "3", "4", "5", "6"].map((n) => [n, n + " o’clock"]),
        ["flat", "Flat"],
      ],
      w.bend,
    );
    const node = div(
      "",
      div("fields witness", field("Shelf", shelf), field("Cone", goal), field("Bend", bend)),
      button(
        "Remove cone",
        () => {
          witnesses.delete(node);
          node.remove();
          add.disabled = false;
        },
        "link remove",
      ),
    );
    witnesses.set(node, () => ({ shelf: shelf.value, cone: goal.value, bend: bend.value }));
    rows.append(node);
    add.disabled = witnesses.size >= 24;
  }
  for (const w of stored.cones) append(w);
  const save = button(
    "Save observations",
    async () => {
      const values = Array.from(witnesses.values(), (read) => read());
      if (
        [...name.value].length > 80 ||
        [notes, load].some((n) => [...n.value].length > 4000) ||
        values.some((w) => [...w.shelf].length > 24) ||
        !started.reportValidity()
      ) {
        error.textContent =
          "Use up to 80 characters for title, 24 for shelf and 4,000 each for load and notes. Check the date.";
        return;
      }
      save.disabled = true;
      try {
        const data = {
          id: r.id,
          rev: stored.rev,
          title: name.value,
          load: load.value,
          notes: notes.value,
          started: started.value ? new Date(started.value).getTime() / 1000 : null,
          cones: values,
          exclude: exclude.box.checked,
        };
        const result = await ctx.link.command("record_notes", data);
        if (!save.isConnected) return;
        stored.rev = result.rev;
        error.textContent = "";
        ctx.saved("Observations saved for firing " + number(r.id) + ".");
      } catch (e) {
        error.textContent = e.message;
      } finally {
        save.disabled = false;
      }
    },
    "primary connected",
  );
  return div(
    "card stack",
    el("h2", "", "Observations"),
    field("Title", name),
    field("Load", load),
    field("Firing notes", notes),
    rows,
    add,
    field("Correct start date and time (optional)", started),
    exclude.label,
    error,
    save,
  );
}
