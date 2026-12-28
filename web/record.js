const ranks = { unset: 0, rtc: 1, browser: 2, ntp: 3 };

// Keep session references until all clock corrections have been read.
// Only the displayed timeline moves. The summary retains the recorded times.
export function digest(text) {
  const sessions = [],
    samples = [],
    events = [];
  let head,
    end,
    session,
    plan,
    outcome = null,
    bad = 0;
  for (const line of text.split("\n")) {
    if (!line) continue;
    let row;
    try {
      row = JSON.parse(line);
    } catch {
      bad++;
      continue;
    }
    if (!row || typeof row !== "object") {
      bad++;
      continue;
    }
    if (Array.isArray(row)) {
      samples.push([session, row]);
      continue;
    }
    if (row.e === "begin" || row.e === "restarted") {
      session = { boot: row.boot, shift: 0, src: "unset", known: true };
      sessions.push(session);
      if (row.e === "begin") {
        head = row;
        plan = row.program?.segments;
      } else outcome ??= "interrupted";
    }
    if (row.e === "clock" && session && ranks[row.src] >= ranks[session.src]) {
      session.offset = row.unix - row.t;
      session.src = row.src;
    }
    if (row.e === "adjusted") plan = row.plan;
    if (row.e === "heating_done") outcome ??= "finished";
    if (row.e === "faulted") outcome ??= "fault";
    if (row.e === "aborted")
      outcome ??= ["restart", "klipper_shutdown"].includes(row.reason) ? "interrupted" : "aborted";
    if (row.e === "end") {
      end = row;
      outcome ??=
        row.summary?.outcome ?? (["restart", "superseded"].includes(row.why) ? "interrupted" : null);
    }
    if ("t" in row) events.push([session, row]);
  }
  for (let i = 1; i < sessions.length; i++) {
    const p = sessions[i - 1],
      s = sessions[i];
    s.shift = p.shift;
    if (p.boot === s.boot) continue;
    s.known = p.src !== "unset" && s.src !== "unset";
    if (s.known) s.shift = Math.max(0, s.offset - p.offset + p.shift);
  }
  const date = sessions.find((s) => s.src !== "unset") ?? sessions[0];
  const at = (s, t) => Math.round((t + (s?.shift ?? 0)) * 10) / 10;
  const points = samples.map(([s, [t, ...values]]) => [at(s, t), ...values]);
  const gaps = [];
  for (let i = 1; i < points.length; i++) {
    const start = points[i - 1][0],
      stop = points[i][0];
    if (stop - start > 3 * (head?.sample_s ?? 10)) gaps.push([start, stop]);
  }
  return {
    head,
    end,
    outcome,
    plan,
    bad,
    gaps,
    samples: points,
    events: events.map(([s, e]) => ({
      ...e,
      t: at(s, e.t),
      ...(e.e === "restarted" && !s.known ? { atLeast: true } : {}),
    })),
    shifts: sessions.map((s) => s.shift),
    started: date?.offset ?? null,
    clock: date?.src ?? null,
  };
}

export const number = (id) => String(id).padStart(4, "0");
export async function readFile(file) {
  const response = await fetch("/kiln/records/" + file, { cache: "no-cache" });
  if (file.endsWith(".notes.json") && [404, 204].includes(response.status)) return null;
  if (!response.ok) throw new Error(`Cannot read ${file} (${response.status})`);
  return file.endsWith(".jsonl") ? digest(await response.text()) : response.json();
}
