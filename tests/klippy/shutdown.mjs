// The simulator at 100 times real speed: the page hears of every shutdown, in order
import assert from "node:assert/strict";
import { setTimeout as wait } from "node:timers/promises";

const socket = new WebSocket(process.argv[2].replace("http", "ws") + "/websocket");
const heard = [];
socket.onmessage = (e) => {
  const { method } = JSON.parse(e.data);
  if (method?.startsWith("notify_klippy_")) heard.push(method.slice("notify_klippy_".length));
};
async function until(count) {
  for (const end = Date.now() + 10_000; heard.length < count; await wait(5))
    assert.ok(Date.now() < end, heard.join());
}

await until(1);
const rounds = 8;
for (let n = 1; n <= rounds; n++) {
  await wait(30 * n); // anywhere between two looks at klippy's state
  socket.send(JSON.stringify({ jsonrpc: "2.0", id: n, method: "printer.emergency_stop" }));
  await until(1 + 3 * n);
}
const round = ["shutdown", "disconnected", "ready"];
assert.deepEqual(heard, ["ready", ...Array(rounds).fill(round).flat()]);
process.exit(0);
