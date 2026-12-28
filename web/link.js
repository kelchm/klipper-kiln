const now = () => performance.now() / 1000;
export const unknown = "Unconfirmed — check the kiln's current status";
export const merge = (status, delta) => ({ ...status, ...delta });

export function freshness(kiln, anchor, time, ready) {
  const age = anchor ? anchor.eventtime + (time - anchor.sent) - kiln.tick_mono_s : Infinity;
  const stale = !ready || !Number.isFinite(age) || age < -1 || age > 3;
  const live =
    !stale &&
    kiln.sensor.valid &&
    kiln.sensor.age_s != null &&
    kiln.sensor.age_s + age <= 3 &&
    kiln.temp_c != null;
  return { age, stale, live, kiln, temp: live ? kiln.temp_c : null };
}

export class Link {
  pending = new Map();
  serial = 0;
  generation = 0;
  ready = false;
  clockDue = false;
  constructor(update, reset, report) {
    this.update = update;
    this.reset = reset;
    this.report = report;
  }
  start() {
    this.connect();
    setInterval(() => {
      if (!document.hidden) this.paint();
    }, 250);
    document.addEventListener("visibilitychange", () => this.visibility());
    window.addEventListener("pagehide", () => this.invalidate());
    window.addEventListener("pageshow", (e) => {
      if (e.persisted) this.visibility();
    });
  }
  visibility() {
    this.invalidate();
    if (!document.hidden && this.ready) this.subscribe();
  }
  view() {
    const state = freshness(
      this.kiln,
      this.anchor,
      now(),
      this.ready && this.socket?.readyState === 1 && !document.hidden,
    );
    // An invalidated clock can still date the last snapshot, never authorize a command.
    if (!this.anchor && this.lastTick != null) state.age = now() - this.lastTick;
    return state;
  }
  paint() {
    const state = this.view();
    this.update(state);
    // Discard the anchor while probing so ticks cannot start overlapping requests.
    // A responsive server may itself have an old snapshot. Limit probes to one per 5 s.
    if (
      this.anchor &&
      this.ready &&
      this.socket?.readyState === 1 &&
      !document.hidden &&
      (state.age < -1 || (state.age >= 5 && now() - this.anchor.sent >= 5))
    ) {
      this.invalidate();
      this.subscribe();
      return;
    }
    if (!state.stale && this.clockDue) {
      this.clockDue = false;
      this.command("set_clock", { unix: Date.now() / 1000 }).catch((e) => this.report(e.message));
    }
  }
  invalidate() {
    if (this.anchor && this.kiln)
      this.lastTick = Math.min(now(), this.anchor.sent + this.kiln.tick_mono_s - this.anchor.eventtime);
    this.generation++;
    this.anchor = null;
    this.paint();
  }
  cancelPending() {
    for (const request of this.pending.values()) request.reject(new Error(unknown));
    this.pending.clear();
  }
  disconnected() {
    this.ready = false;
    this.invalidate();
    this.cancelPending();
  }
  connect() {
    const socket = (this.socket = new WebSocket("ws://" + location.host + "/websocket"));
    socket.onclose = () => {
      this.disconnected();
      setTimeout(() => this.connect(), 1500);
    };
    socket.onmessage = (e) => this.receive(JSON.parse(e.data));
    socket.onopen = async () => {
      try {
        await this.rpc("server.connection.identify", {
          client_name: "Kiln",
          version: "1",
          type: "web",
          url: location.origin + "/kiln/",
        });
        const info = await this.rpc("server.info");
        if (!this.ready && info.klippy_state === "ready") this.onReady();
      } catch {
        socket.close();
      }
    };
  }
  onReady() {
    this.invalidate();
    this.ready = this.clockDue = true;
    if (!document.hidden) this.subscribe();
  }
  async subscribe() {
    const generation = ++this.generation;
    const sent = now();
    let reply;
    try {
      reply = await this.rpc("printer.objects.subscribe", {
        objects: { kiln: null, webhooks: ["state", "state_message"] },
      });
    } catch {
      if (generation === this.generation) this.socket.close();
      return;
    }
    if (generation !== this.generation) return;
    const { eventtime, status } = reply;
    if (now() - sent > 1) return this.subscribe();
    // A new snapshot with a future tick cannot repair the clock. Back off via reconnect.
    if (!status.kiln || status.webhooks?.state !== "ready" || status.kiln.tick_mono_s > eventtime + 1) {
      this.socket.close();
      return;
    }
    if (this.kiln && this.kiln.boot_id !== status.kiln.boot_id) this.reboot();
    this.anchor = { eventtime, sent };
    this.kiln = status.kiln;
    this.paint();
  }
  reboot() {
    this.cancelPending();
    this.anchor = null;
    this.lastTick = null;
    this.kiln = null;
    this.clockDue = true;
    this.reset();
  }
  receive({ id, method, params, result, error }) {
    if (id != null) {
      const request = this.pending.get(id);
      if (!request) return; // Late reply
      this.pending.delete(id);
      if (error) request.reject(new Error(error.message));
      else request.resolve(result);
    } else if (method === "notify_klippy_ready") this.onReady();
    else if (["notify_klippy_shutdown", "notify_klippy_disconnected"].includes(method))
      this.disconnected();
    else if (method === "notify_status_update" && this.anchor) {
      const { kiln, webhooks } = params[0];
      if (webhooks?.state && webhooks.state !== "ready") return this.disconnected();
      if (!kiln) return;
      if (kiln.boot_id && kiln.boot_id !== this.kiln.boot_id) {
        this.invalidate();
        this.reboot();
        this.subscribe();
      } else {
        this.kiln = merge(this.kiln, kiln);
        this.paint();
      }
    }
  }
  rpc(method, params = {}) {
    return new Promise((resolve, reject) => {
      if (this.socket?.readyState !== 1) return reject(new Error(unknown));
      const id = ++this.serial;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(unknown));
      }, 3000);
      this.pending.set(id, {
        resolve: (value) => {
          clearTimeout(timer);
          resolve(value);
        },
        reject: (error) => {
          clearTimeout(timer);
          reject(error);
        },
      });
      this.socket.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }));
    });
  }
  async command(name, params = {}, shown) {
    const { stale, live, kiln } = this.view();
    if (name === "abort") params = {};
    else {
      if (stale) throw new Error("Stale status. Check the kiln.");
      if (shown) {
        if (
          shown.change !== kiln.change ||
          shown.boot_id !== kiln.boot_id ||
          !kiln.actions.includes(name) ||
          (["start", "manual"].includes(name) && !live)
        )
          throw new Error("The kiln has changed. Review its current status.");
        params = { ...params, expect_change: shown.change };
      }
    }
    // Only a normal controller result confirms whether a firing command ran.
    const result = await this.rpc("printer.kiln." + name, params).catch((error) => {
      if (shown || name === "abort") throw new Error(unknown);
      throw error;
    });
    if (!result?.ok) {
      const error = result?.error;
      throw Object.assign(new Error([error?.text ?? unknown, ...(error?.problems ?? [])].join("\n")), {
        code: error?.code,
      });
    }
    return result;
  }
}
