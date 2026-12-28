import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { digest } from "../../web/record.js";
import { celsius, delta, fahrenheit, lines, rateC, rateF, schedule } from "../../web/curve.js";
import { canonical } from "../../web/programs.js";
import { cones } from "../../web/ui.js";
import { Link, freshness, merge, unknown } from "../../web/link.js";

const fixture = (name) => new URL("../fixtures/contract/" + name, import.meta.url);
const read = (name) => readFileSync(fixture(name), "utf8");
const json = (name) => JSON.parse(read(name));

for (const [id, expected] of Object.entries(json("records_expected.json"))) {
  test("record " + id + " · " + expected.about, () => {
    const d = digest(read("records/" + id + ".jsonl"));
    const { about, ...fields } = expected;
    assert.deepEqual(
      {
        samples: d.samples.length,
        last_t: d.samples.at(-1)[0],
        gaps: d.gaps,
        shifts: d.shifts,
        started: d.started,
        clock: d.clock,
        outcome: d.outcome,
        skipped_lines: d.bad,
        plan_as_fired: d.plan,
      },
      fields,
    );
  });
}
test("late clock corrections, equal ranks and unknown power loss", () => {
  const d = digest(
    [
      { e: "begin", t: 0, boot: "one", unix: 5, clock_src: "unset" },
      { e: "restarted", t: 10, boot: "two" },
      { e: "clock", t: 10, unix: 35, src: "rtc" },
      { e: "end", summary: { outcome: "interrupted" }, t: 20 },
      { e: "clock", t: 30, unix: 80, src: "browser" },
      { e: "clock", t: 40, unix: 91, src: "browser" },
      { e: "clock", t: 50, unix: 123, src: "rtc" },
    ]
      .map((x) => JSON.stringify(x))
      .join("\n"),
  );
  assert.equal(d.started, 51);
  assert.equal(d.clock, "browser");
  assert.equal(d.events[1].atLeast, true);
});
test("whole Fahrenheit targets and rates round trip without drift", () => {
  for (let f = 68; f <= 2246; f++) assert.equal(fahrenheit(celsius(f)), f);
  for (let f = 2; f <= 5400; f++) assert.equal(rateF(rateC(f)), f);
  assert.equal(delta(2110, 1148.89), 5.55);
  assert.equal(canonical("2200", 1204.5, fahrenheit, celsius), 1204.5);
  assert.equal(canonical("2199", 1204.5, fahrenheit, celsius), celsius(2199));
  assert.equal(canonical("108", 60.07, rateF, rateC), 60.07);
  assert(cones.includes("06") && cones.includes("6"));
  assert.equal(new Set(cones).size, 32);
});
test("nominal time uses the selected step, positive rates on descent and full speed", () => {
  const p = json("programs/valid/glaze_6_slow_cool.json");
  assert.equal(Math.round(schedule(p.segments).total), 52529);
  assert.equal(schedule(p.segments, 1204.44, 5).points.length, 2);
  const plan = schedule([
    { target_c: 220, rate_c_per_h: null, hold_s: 1 },
    { target_c: 120, rate_c_per_h: 100, hold_s: 0 },
  ]);
  assert.deepEqual(plan.points, [
    [0, 20],
    [3600, 220],
    [3601, 220],
    [7201, 120],
  ]);
});
test("measurements break across missing readings and gaps over 30 seconds", () => {
  const data = [
    [0, 2],
    [30, 1],
    [61, 3],
    [65, null],
    [70, 4],
  ];
  assert.deepEqual(lines(data), [[data[0], data[1]], [data[2]], [data[4]]]);
});
for (const name of readdirSync(fixture("status"))) {
  test("freshness · " + name, () => {
    const {
      expect,
      result: {
        eventtime,
        status: { kiln },
      },
    } = json("status/" + name);
    const f = freshness(kiln, { eventtime, sent: 10 }, 10, true);
    assert.equal(f.stale, expect.stale);
    assert.equal(f.live, expect.reading_live);
    assert.equal(f.temp, f.live ? kiln.temp_c : null);
  });
}
const ramp = json("status/ramp.json").result.status.kiln;
test("freshness includes transport time, independently expires the reading and status", () => {
  const anchor = { eventtime: ramp.tick_mono_s, sent: 10 };
  assert(freshness(ramp, anchor, 12.7, true).live);
  assert(!freshness(ramp, anchor, 12.9, true).live);
  assert(!freshness(ramp, anchor, 13, true).stale);
  assert(freshness(ramp, anchor, 13.01, true).stale);
  assert(freshness(ramp, anchor, 10, false).stale);
  assert(freshness(ramp, null, 10, true).stale);
});
test("replace complete values, including null and arrays", () => {
  const next = merge(ramp, { sensor: { valid: false }, setpoint_c: null, plan: [] });
  assert.deepEqual(next.sensor, { valid: false });
  assert.equal(next.setpoint_c, null);
  assert.deepEqual(next.plan, []);
  assert.equal(next.name, ramp.name);
  assert(ramp.sensor.valid);
});
test("reboot invalidates pending requests and requires a fresh subscription", async () => {
  let resets = 0,
    subscriptions = 0;
  const link = new Link(
    () => {},
    () => resets++,
  );
  link.view = () => ({ stale: true });
  link.socket = { readyState: 1, send() {} };
  link.kiln = ramp;
  link.anchor = {};
  link.subscribe = () => subscriptions++;
  const pending = link.rpc("printer.kiln.pause");
  link.receive({ method: "notify_status_update", params: [{ kiln: { boot_id: "new" } }] });
  await assert.rejects(pending, { message: unknown });
  assert.equal(resets, 1);
  assert.equal(subscriptions, 1);
  assert.equal(link.kiln, null);
  assert.equal(link.anchor, null);
});
test("only abort can pass a synchronous stale check and always sends empty arguments", async () => {
  const link = new Link();
  link.view = () => ({ stale: true });
  const requests = [];
  link.rpc = async (...args) => {
    requests.push(args);
    return { ok: true };
  };
  await assert.rejects(link.command("pause", {}, ramp));
  await link.command("abort", { expect_change: 17 }, ramp);
  assert.deepEqual(requests, [["printer.kiln.abort", {}]]);
});
test("shutdown invalidates status and an unanswered command is never replayed", async () => {
  const link = new Link(() => {});
  let calls = 0;
  link.socket = {
    readyState: 1,
    send() {
      calls++;
    },
  };
  link.view = () => ({ kiln: ramp, stale: false });
  link.anchor = {};
  const pending = link.command("pause", {}, ramp);
  link.receive({ method: "notify_klippy_shutdown" });
  await assert.rejects(pending, { message: unknown });
  link.receive({ id: 1, result: { ok: true } });
  assert.equal(calls, 1);
  assert.equal(link.anchor, null);
});
test("subscribe rejects a slow anchor and ignores a reply invalidated while hidden", async (t) => {
  const clock = t.mock.method(performance, "now");
  clock.mock.mockImplementation(() => 0);
  const paints = [];
  const link = new Link(() => paints.push(link.anchor));
  link.view = () => ({ stale: true });
  let calls = 0;
  link.rpc = async (method, params) => {
    assert.equal(method, "printer.objects.subscribe");
    assert.deepEqual(params, { objects: { kiln: null, webhooks: ["state", "state_message"] } });
    calls++;
    clock.mock.mockImplementation(() => (calls === 1 ? 1100 : 1200));
    return { eventtime: ramp.tick_mono_s, status: { kiln: ramp, webhooks: { state: "ready" } } };
  };
  await link.subscribe();
  assert.deepEqual(paints, [{ eventtime: ramp.tick_mono_s, sent: 1.1 }]);
  const previous = link.subscribe();
  link.invalidate();
  await previous;
  assert.equal(link.anchor, null);
  assert.equal(paints.length, 2);
});
test("firing commands carry the displayed counter and controller problems survive rejection", async () => {
  const link = new Link();
  link.view = () => ({ kiln: ramp, live: true, stale: false });
  const calls = [];
  link.rpc = async (method, args) => {
    calls.push([method, args]);
    return { ok: false, error: { code: "invalid", text: "Invalid", problems: ["One", "Two"] } };
  };
  await assert.rejects(link.command("skip", {}, ramp), {
    message: "Invalid\nOne\nTwo",
    code: "invalid",
  });
  await assert.rejects(link.command("pause", {}, { ...ramp, change: 0 }));
  assert.deepEqual(calls, [["printer.kiln.skip", { expect_change: ramp.change }]]);
});

for (const age of [-2, 5]) {
  test(`status age ${age}s disables heat and probes the open socket once`, async (t) => {
    globalThis.document = { hidden: false };
    t.after(() => delete globalThis.document);
    t.mock.method(performance, "now", () => 10000);
    const link = new Link(() => {});
    const sent = [];
    let closed = false;
    link.socket = {
      readyState: 1,
      send: (data) => sent.push(JSON.parse(data).method),
      close: () => (closed = true),
    };
    link.ready = true;
    link.kiln = ramp;
    link.anchor = { eventtime: ramp.tick_mono_s + age - 10, sent: 0 };
    assert(link.view().stale);
    assert.equal(link.view().temp, null);
    let expire;
    t.mock.method(globalThis, "setTimeout", (callback, ms) => {
      assert.equal(ms, 3000);
      expire = callback;
    });
    link.paint();
    link.paint();
    assert.deepEqual(sent, ["printer.objects.subscribe"]);
    expire();
    await Promise.resolve();
    assert(closed);
  });
}

test("disconnect preserves the increasing age of the last known fault", (t) => {
  let time = 10000;
  t.mock.method(performance, "now", () => time);
  const link = new Link(() => {});
  link.kiln = json("status/fault.json").result.status.kiln;
  link.anchor = { eventtime: link.kiln.tick_mono_s, sent: 9 };
  link.disconnected();
  assert.equal(link.view().age, 1);
  time += 4000;
  link.invalidate();
  assert.equal(link.view().age, 5);
  assert(link.view().stale);
});

test("a Klippy RPC error leaves firing commands unconfirmed", async () => {
  const link = new Link();
  link.view = () => ({ kiln: ramp, stale: false });
  link.socket = { readyState: 1, send() {} };
  for (const name of ["pause", "abort"]) {
    const pending = link.command(name, {}, name === "pause" ? ramp : undefined);
    link.receive({ id: link.serial, error: { message: "Klippy disconnected" } });
    await assert.rejects(pending, { message: unknown });
  }
});
