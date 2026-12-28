// Run by pytest with a temporary Chrome profile and a loopback mock server.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";
import { setTimeout as wait } from "node:timers/promises";

const [chrome, profile, origin] = process.argv.slice(2);
const browser = spawn(
  chrome,
  [
    "--headless=new",
    "--remote-debugging-pipe",
    "--user-data-dir=" + profile,
    "--disable-background-networking",
    "--disable-extensions",
    "--no-first-run",
    "--disable-sync",
    "--disable-component-update",
    "--no-default-browser-check",
    "about:blank",
  ],
  { stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"] },
);
let serial = 0,
  sessionId,
  buffer = "";
const pending = new Map(),
  errors = [];
function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++serial;
    pending.set(id, { resolve, reject });
    browser.stdio[3].write(JSON.stringify({ id, method, params, sessionId }) + "\0");
  });
}
browser.stdio[4].setEncoding("utf8").on("data", (data) => {
  buffer += data;
  while (buffer.includes("\0")) {
    const end = buffer.indexOf("\0");
    const { id, result, error, method, params } = JSON.parse(buffer.slice(0, end));
    buffer = buffer.slice(end + 1);
    if (id && pending.has(id)) {
      const task = pending.get(id);
      pending.delete(id);
      if (error) task.reject(error);
      else task.resolve(result);
    }
    if (method === "Runtime.exceptionThrown")
      errors.push(params.exceptionDetails.exception?.description ?? params.exceptionDetails.text);
    if (method === "Runtime.consoleAPICalled" && params.type === "error") errors.push(params.args);
    if (method === "Log.entryAdded" && params.entry.level === "error") errors.push(params.entry);
  }
});
const timeout = setTimeout(() => {
  browser.kill();
  process.exit(1);
}, 60000);
async function evaluate(expression) {
  const response = await send("Runtime.evaluate", {
    expression,
    returnByValue: true,
    awaitPromise: true,
  });
  if (response.exceptionDetails) throw Error(response.exceptionDetails.exception.description);
  return response.result.value;
}
async function until(expression) {
  for (let n = 0; n < 100; n++) {
    if (await evaluate(expression)) return;
    await wait(50);
  }
  throw Error(
    expression +
      " failed\n" +
      (await evaluate("document.visibilityState+document.body.innerText")) +
      "\n" +
      JSON.stringify(errors),
  );
}
async function click(text) {
  const selector = `[...document.querySelectorAll('dialog[open] button,body:not(:has(dialog[open])) button')].find(b=>b.offsetWidth && !b.disabled && b.textContent.trim().startsWith(${JSON.stringify(text)}))`;
  await until("!!" + selector);
  await evaluate(selector + ".click()");
}
const visible = (text) => until("document.body.innerText.includes(" + JSON.stringify(text) + ")");
const fill = (selector, value) =>
  evaluate(
    `(()=>{const input=document.querySelector('${selector}');input.value=${JSON.stringify(value)};input.dispatchEvent(new Event("input",{bubbles:true}))})()`,
  );
const mode = (query) => fetch(origin + "/mock?" + query);
async function layout(name) {
  await wait(60);
  assert.equal(
    await evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"),
    0,
    name,
  );
  assert.deepEqual(
    await evaluate(
      `[...document.querySelectorAll("button,dialog[open],.card,.plot,input,select")].filter(e=>e.offsetWidth && (e.getBoundingClientRect().right>innerWidth+1 || e.getBoundingClientRect().left< -1)).map(e=>e.outerHTML.slice(0,100))`,
    ),
    [],
    name,
  );
  if (process.env.KILN_SCREENSHOTS) {
    const shot = await send("Page.captureScreenshot", { format: "png" });
    writeFileSync(process.env.KILN_SCREENSHOTS + "/" + name + ".png", Buffer.from(shot.data, "base64"));
  }
}
async function size(width) {
  await send("Emulation.setDeviceMetricsOverride", {
    width,
    height: width === 320 ? 690 : width === 390 ? 844 : 900,
    deviceScaleFactor: 1,
    mobile: width < 800,
  });
}
try {
  const page = (await send("Target.getTargets")).targetInfos.find((t) => t.type === "page");
  sessionId = (await send("Target.attachToTarget", { targetId: page.targetId, flatten: true }))
    .sessionId;
  for (const domain of ["Runtime", "Log", "Page"]) await send(domain + ".enable");
  await size(320);
  await send("Page.navigate", { url: origin + "/kiln/?state=ramp&mode=disconnect" });
  await visible("Status unknown");
  await click("Stop firing");
  await mode("mode=normal");
  await visible("Climbing");
  assert(await evaluate("document.querySelector('dialog').open"));
  await click("Cancel");
  await until("document.querySelector('.measured')");
  for (const width of [320, 390, 1366]) {
    await size(width);
    await layout("ramp-" + width);
    const sideBySide = await evaluate(`(() => {
      const [left,right] = [...document.querySelector("#now .columns").children].map(el=>el.getBoundingClientRect());
      return right.left >= left.right && right.top === left.top;
    })()`);
    assert.equal(sideBySide, width === 1366, "Firing plan beside the curve only on laptop");
  }
  await size(320);
  const states = {
    hold: "Holding",
    paused: "Paused",
    waiting: "Waiting for the kiln",
    levelled_off: "Levelled off",
    controlled_cooling: "Controlled cooling",
    cooling: "Cooling naturally",
    aborted_cooling: "Stopped by panel",
    complete: "Reached the",
    fault: "No thermocouple reading",
    reading_lost: "Chamber reading unavailable",
    manual: "Manual",
    stale: "Status unknown",
    restarted_fault: "The SSR heatsink got too hot",
    interrupted: "Interrupted",
    idle: "Idle",
  };
  for (const [state, text] of Object.entries(states)) {
    await mode("state=" + state);
    await visible(text);
    for (const width of [320, 390, 1366]) {
      await size(width);
      await layout(state + "-" + width);
    }
    if (state === "reading_lost" || state === "fault")
      assert.equal(await evaluate("document.querySelector('.number').textContent"), "—");
    if (state === "fault") {
      await mode("mode=disconnect");
      await until("/Last known fault · [0-9]+s ago · No thermocouple reading/.test(document.body.innerText)");
      await mode("mode=normal");
    }
    if (state === "stale") {
      assert.equal(await evaluate("document.querySelector('#now .number, #now .stats')"), null);
      await click("Stop firing");
      await click("Cancel");
    }
  }
  // Closing the record after cooling leaves the idle controller's change counter alone.
  await mode("mode=recording");
  await visible("Firing 0004");
  await visible("open · — peak");
  await mode("mode=closed");
  await visible("finished · 200°F peak");
  await mode("mode=normal");
  await size(390);
  await click("Dismiss");
  await click("Choose a program");
  await click("SlowCool");
  await click("Review start");
  await mode("state=ramp");
  await until("!document.querySelector('dialog').open");
  await mode("state=idle");
  await click("Review start");
  await evaluate("document.querySelector('dialog input').click()");
  await fill("dialog select", "4");
  await visible("Cool to 2,100°F");
  await fill("dialog select", "2");
  await visible("Skips step 1");
  assert(await evaluate("document.querySelector('dialog .primary').disabled"));
  await evaluate("document.querySelector('dialog input').click()");
  await layout("review");
  await click("Start firing");
  await visible("Climbing · 2");
  await click("Adjust");
  await layout("adjust");
  await visible("New target · 2,011°F to 2,190°F");
  for (const endpoint of ["2011", "2190"]) {
    await fill("dialog .field:last-of-type input", endpoint);
    assert(await evaluate("[...document.querySelectorAll('dialog button')].some(b=>b.textContent==='Set target' && !b.disabled)"));
  }
  await click("+5 min");
  await visible("Hold 20 min");
  await click("Adjust");
  await fill("dialog .field:last-of-type input", "2110");
  await click("Set target");
  await visible("2,110°F");
  await click("Adjust");
  await click("Pause");
  await visible("Paused");
  await click("Adjust");
  await click("Resume");
  await visible("Climbing");
  await click("Adjust");
  await click("Skip step");
  await click("Skip step");
  await visible("Climbing · 3");
  await click("Stop firing");
  await click("Stop firing");
  await visible("Stopped by web");
  await click("Programs");
  await click("Edit program");
  for (const width of [320, 1366, 390]) {
    await size(width);
    await layout("editor-" + width);
  }
  await fill(".editor .fields input", "0");
  assert(await evaluate("document.querySelector('.editor .primary').disabled"));
  await fill(".editor .fields input", "120");
  await mode("mode=conflict");
  await click("Save");
  await visible("Changed somewhere else");
  assert.equal(await evaluate("document.querySelector('.editor .fields input').value"), "120");
  await mode("mode=normal");
  await click("Save");
  await visible("Program saved");
  await click("Dismiss");
  await click("Logbook");
  await until("document.querySelector('#logbook .tile')?.textContent.startsWith('SlowCool')");
  await evaluate("document.querySelector('#logbook .tile').click()");
  await visible("Program as fired");
  await evaluate("document.querySelector('#logbook summary').click()");
  await visible("2,110°F");
  await click("‹ Logbook");
  await click("Thermocouple came loose");
  await until("!!document.querySelector('#logbook textarea')");
  for (const width of [320, 1366, 390]) {
    await size(width);
    await layout("notes-" + width);
  }
  await click("+ Witness cone");
  await fill("#logbook label:nth-of-type(3) textarea", "Test shelf");
  await mode("mode=conflict");
  await click("Save observations");
  await visible("Changed somewhere else");
  assert.equal(
    await evaluate("document.querySelector('#logbook label:nth-of-type(3) textarea').value"),
    "Test shelf",
  );
  await mode("mode=normal");
  await click("Save observations");
  await visible("Observations saved");
  await click("‹ Logbook");
  await click("Now");
  await mode("state=idle");
  await visible("Idle");
  await click("Manual hold");
  await fill("dialog input", "200");
  await evaluate("document.querySelector('dialog input[type=checkbox]').click()");
  await click("Start firing");
  await visible("Climbing · 1");
  await mode("mode=timeout");
  await click("Adjust");
  await click("+10 min");
  await visible("Hold 4h 10m");
  await click("Stop firing");
  await click("Cancel");
  await visible("Unconfirmed");
  await mode("mode=normal");
  await click("Programs");
  await click("+ New");
  await fill(".editor .split input", "Typed draft");
  await click("Now");
  await click("Programs");
  assert.equal(await evaluate("document.querySelector('.editor .split input').value"), "Typed draft");
  await mode("state=restarted_fault");
  await visible("The SSR heatsink got too hot");
  assert.equal(await evaluate("document.querySelector('.editor')"), null);
  await click("Clear fault");
  await click("Acknowledge");
  await click("Logbook");
  await mode("mode=disconnect");
  await visible("Stale");
  await until("!!document.querySelector('#logbook .tile')");
  await evaluate(
    "[...document.querySelectorAll('#logbook .tile')].find(b=>b.textContent.includes('0004')).click()",
  );
  await visible("date not certain");
  await visible("Program as fired");
  assert.equal(await evaluate("document.querySelector('#logbook .connected').offsetWidth"), 0);
  assert.deepEqual(errors, []);
  console.log(
    "16 states, 320/390/1366px, start, adjust, stop, editor, conflicts, notes, timeout, reboot, offline logbook · no console or page errors",
  );
} finally {
  clearTimeout(timeout);
  browser.kill();
}
