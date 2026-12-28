import assert from "node:assert/strict";
import { once } from "node:events";
const base = process.argv[2];
const ws = new WebSocket(base.replace("http:", "ws:") + "/websocket");
await once(ws, "open");
let id = 0;
function rpc(method, params = {}) {
  return new Promise((resolve) => {
    const seq = ++id;
    function message(e) {
      const reply = JSON.parse(e.data);
      if (reply.id !== seq) return;
      ws.removeEventListener("message", message);
      resolve(reply.result);
    }
    ws.addEventListener("message", message);
    ws.send(JSON.stringify({ jsonrpc: "2.0", method, params, id: seq }));
  });
}
try {
  assert.equal((await rpc("server.info")).klippy_state, "ready");
  const {
    status: { kiln },
  } = await rpc("printer.objects.subscribe", {
    objects: { kiln: null, webhooks: ["state", "state_message"] },
  });
  assert.equal(kiln.state, "idle");
  const get = await rpc("printer.kiln.program_get", { id: "glaze_6_slow_cool" });
  const start = {
    program: get.program.id,
    segment: 2,
    rev: get.program.rev,
    digest: get.digest,
    expect_change: kiln.change,
  };
  assert.equal(get.digest, "e50d2ecf6f293395");
  assert.equal((await rpc("printer.kiln.start", { ...start, digest: "bad" })).error.code, "conflict");
  assert.equal((await rpc("printer.kiln.start", { ...start, expect_change: 0 })).error.code, "stale");
  assert.equal((await rpc("printer.kiln.start", start)).change, kiln.change + 2);
  assert.equal((await rpc("printer.kiln.skip", { expect_change: kiln.change })).error.code, "stale");
  const stop = await rpc("printer.kiln.abort", { expect_change: 0 });
  assert.equal(stop.change, kiln.change + 3);
  assert.deepEqual(await rpc("printer.kiln.abort"), stop);
  const edit = { ...get.program, name: "Updated" };
  assert.equal((await rpc("printer.kiln.program_save", { program: edit })).program.rev, 4);
  assert.equal((await rpc("printer.kiln.program_save", { program: edit })).error.code, "conflict");
  assert.ok((await rpc("printer.kiln.program_delete", { id: edit.id, rev: 4 })).ok);
  const notes = {
    id: 2,
    rev: 0,
    title: "Test",
    load: "",
    notes: "",
    started: null,
    exclude: false,
    cones: [{ shelf: "Top", cone: "06", bend: "4" }],
  };
  assert.equal((await rpc("printer.kiln.record_notes", notes)).rev, 1);
  assert.equal((await rpc("printer.kiln.record_notes", notes)).error.code, "conflict");
  const data = await fetch(base + "/kiln/records/0002.notes.json");
  assert.equal((await data.json()).cones[0].cone, "06");
  assert.ok((await rpc("printer.kiln.record_delete", { id: 2 })).ok);
  assert.equal((await fetch(base + "/kiln/records/0002.jsonl")).status, 404);
} finally {
  ws.close();
}
