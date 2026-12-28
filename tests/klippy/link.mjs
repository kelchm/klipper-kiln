// The web page's own connection code against the simulator, at 100 times real speed
import assert from "node:assert/strict";
import { setTimeout as wait } from "node:timers/promises";

const base = process.argv[2];
const quiet = { addEventListener() {} };
Object.assign(globalThis, {
  window: quiet,
  document: { ...quiet, hidden: false },
  location: new URL(base),
});
const { Link } = await import("../../web/link.js");

let view,
  resets = 0;
const reports = [];
const link = new Link(
  (state) => (view = state),
  () => resets++,
  (text) => reports.push(text),
);
link.start();
const post = (what, body) => fetch(base + "/sim/api/" + what, { method: "POST", body: JSON.stringify(body) });
async function until(what, done, seconds = 15) {
  for (const end = Date.now() + seconds * 1000; !done(); await wait(20))
    assert.ok(Date.now() < end, `${what}: ${JSON.stringify(view)}`);
}
// Simulated time runs far ahead of the page's. Nothing may look old, or from the future
async function live(seconds) {
  for (const end = Date.now() + seconds * 1000; Date.now() < end; await wait(50))
    assert.ok(view.live && view.age > -0.5 && view.age < 1, JSON.stringify(view));
}

await until("live", () => view?.live);
await live(2);

const { programs } = await link.command("programs");
const { id, rev, digest } = programs.find((p) => p.id === "bisque_06");
await link.command("start", { program: id, rev, digest }, view.kiln);
await until("ramp", () => view.kiln.state === "ramp" && view.kiln.contactor);
await live(1);
const record = view.kiln.record.id;

for (const ssr of ["on", "off"]) {
  const before = resets;
  await post("kill", { ssr });
  await until("a new start", () => resets === before + 1 && view.live && view.kiln?.record.id);
  assert.equal(view.kiln.interrupted.ended_by, "power_or_crash");
  assert.equal(view.kiln.contactor, false);
  if (ssr === "on") {
    assert.equal(view.kiln.record.id, record);
    await link.command("manual", { target_c: 300 }, view.kiln);
    await until("hot enough to be off at times", () => view.kiln.temp_c > 100);
  }
}
await live(1);
await link.command("acknowledge", {}, view.kiln);
await until("acknowledged", () => view.kiln.interrupted === null);
await link.command("abort");
const index = await (await fetch(base + "/kiln/records/index.json")).json();
assert.equal(index.records.length, 2);
assert.deepEqual(reports, []);
process.exit(0);
