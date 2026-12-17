// CarPi over Bluetooth LE (Web Bluetooth): a live dashboard of the link, the car's OBD-II port and
// the Pi itself, plus picking what the logger records (presets and tag).
// Protocol: newline-terminated JSON lines both ways; see carpi_control.py in the repo.
// ?demo (or the "Try the demo" button) swaps the Bluetooth link for a simulated CarPi.
// ?demo=unplugged simulates a Pi that's powered but not on the OBD port.
// ?debug shows a log of every request sent and every Bluetooth notification received.
"use strict";

const SERVICE = "6c2a0001-4f3b-4d1e-9a57-3c8e2b7d5f10";
const RX = "6c2a0002-4f3b-4d1e-9a57-3c8e2b7d5f10";   // we write requests
const TX = "6c2a0003-4f3b-4d1e-9a57-3c8e2b7d5f10";   // CarPi notifies replies
const CHUNK = 180;              // bytes per write; longer writes are split by the phone's BLE stack
const RETRY_AFTER_MS = 6000;    // no reply by then: subscribe to replies again and resend once
const REPLY_TIMEOUT_MS = 10000;
const STATUS_EVERY_MS = 2000;   // carpi_ble.py samples the Pi every 2 s
const STALE_MS = 8000;          // no reply for this long: the link is "not responding"
const DEFAULT_REQ_PER_S = 100;  // one value per request (older logger): ~7.7 rows/s x 13 requests
const VALUES_PER_S = 145;       // up to six values per request (Dec 2026): ~11 rows/s x 13 values, engine running
const DEFAULT_HZ = 20;          // carpi_logger.py --hz
const NAME_OK = /^[\w .()&+-]{1,32}$/u;
const TAG_OK = /^[A-Za-z0-9._-]{1,32}$/;
const STATES = {
  waiting: "Waiting for the car",
  detecting: "Car awake, looking for the engine",
  ignition_off: "Car awake, engine off",
  offline: "Logger isn't running",
  unknown: "Logger status unknown",
};

const DEBUG = new URLSearchParams(location.search).has("debug");
const debugLines = [];
function dbg(text) {
  if (!DEBUG) return;
  const t = new Date();
  const stamp = `${t.toTimeString().slice(0, 8)}.${String(t.getMilliseconds()).padStart(3, "0")}`;
  debugLines.push(`${stamp} ${text}`);
  if (debugLines.length > 200) debugLines.shift();
  const pre = document.querySelector("#debug-log");
  if (pre) { pre.textContent = debugLines.join("\n"); pre.scrollTop = pre.scrollHeight; }
}

const enc = new TextEncoder();
const dec = new TextDecoder();
const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

function store(key, value) {
  try {
    if (value === undefined) return JSON.parse(localStorage.getItem(key));
    localStorage.setItem(key, JSON.stringify(value));
  } catch { return null; }
}

// ---------- links ----------

class BleLink {
  constructor() {
    this.rid = 0;
    this.pending = new Map();
    this.buf = new Uint8Array(0);
    this.queue = Promise.resolve();
    this.onclose = null;
    this.onData = (e) => this.data(e.target.value);
  }

  get connected() { return !!(this.device && this.device.gatt.connected); }
  get name() { return (this.device && this.device.name) || "CarPi"; }

  async connect() {
    if (!this.device) {
      this.device = await navigator.bluetooth.requestDevice({ filters: [{ services: [SERVICE] }] });
      this.device.addEventListener("gattserverdisconnected", () => this.closed());
    }
    await this.device.gatt.connect();
    dbg(`GATT connected to ${this.name}`);
    await this.subscribe();                 // first encrypted access: Android shows the pairing prompt
    await this.write(enc.encode("\n"));     // flush a half line the Pi may hold from a dropped link
  }

  // (Re)look up the characteristics and subscribe to replies. Also used when a reply goes
  // missing: on the first connection after pairing Android re-reads the services, which can
  // leave the old subscription dead.
  async subscribe() {
    const service = await this.device.gatt.getPrimaryService(SERVICE);
    this.rx = await service.getCharacteristic(RX);
    const tx = await service.getCharacteristic(TX);
    if (this.tx) {
      this.tx.removeEventListener("characteristicvaluechanged", this.onData);
      if (this.tx === tx) { try { await tx.stopNotifications(); } catch { /* already off */ } }
    }
    this.tx = tx;
    tx.addEventListener("characteristicvaluechanged", this.onData);
    await tx.startNotifications();
    if (this.buf.length) dbg(`dropped ${this.buf.length} B of a half-received reply`);
    this.buf = new Uint8Array(0);           // a half-received reply is useless now
    dbg("subscribed to replies (TX notifications on)");
  }

  disconnect() { if (this.connected) this.device.gatt.disconnect(); }

  closed() {
    for (const p of this.pending.values()) p.reject(new Error("Disconnected"));
    this.pending.clear();
    if (this.onclose) this.onclose();
  }

  data(view) {
    const chunk = new Uint8Array(view.buffer, view.byteOffset, view.byteLength);
    const merged = new Uint8Array(this.buf.length + chunk.length);
    merged.set(this.buf);
    merged.set(chunk, this.buf.length);
    this.buf = merged;
    dbg(`← notification ${chunk.length} B (${this.buf.length} B waiting for a newline)`);
    let i;
    while ((i = this.buf.indexOf(10)) >= 0) {
      const line = dec.decode(this.buf.slice(0, i));
      this.buf = this.buf.slice(i + 1);
      let msg;
      try { msg = JSON.parse(line); } catch {
        dbg(`✗ ${line.length}-char line isn't valid JSON: ${line.slice(0, 50)} … ${line.slice(-30)}`);
        continue;
      }
      const p = this.pending.get(msg.rid);
      if (!p) { dbg(`reply for rid ${msg.rid}, which isn't pending (already answered or timed out)`); continue; }
      dbg(`✓ reply to rid ${msg.rid}: ${line.length} chars, ok=${msg.ok}`);
      this.pending.delete(msg.rid);
      if (msg.ok) p.resolve(msg); else p.reject(new Error(msg.error || "CarPi refused"));
    }
  }

  async write(bytes) {
    const send = (this.rx.writeValueWithResponse || this.rx.writeValue).bind(this.rx);
    for (let i = 0; i < bytes.length; i += CHUNK) await send(bytes.slice(i, i + CHUNK));
  }

  request(cmd, args = {}) {
    const rid = ++this.rid;
    const line = enc.encode(JSON.stringify({ rid, cmd, ...args }) + "\n");
    dbg(`→ ${cmd} rid ${rid} (${line.length} B)`);
    return new Promise((resolve, reject) => {
      let timer;
      const arm = (ms, fn) => { clearTimeout(timer); timer = setTimeout(fn, ms); };
      this.pending.set(rid, {
        resolve: (v) => { clearTimeout(timer); resolve(v); },
        reject: (e) => { clearTimeout(timer); reject(e); },
      });
      // one request on the wire at a time, so chunks of two requests never interleave
      const send = () => {
        this.queue = this.queue.then(() => this.write(line)).catch((e) => {
          const p = this.pending.get(rid);
          if (p) { this.pending.delete(rid); p.reject(e); }
        });
      };
      // No reply in time: subscribe again and resend once. Every command is safe to repeat, and
      // both copies carry the same rid, so whichever reply arrives first wins.
      arm(RETRY_AFTER_MS, async () => {
        if (!this.pending.has(rid)) return;
        dbg(`… no reply to rid ${rid} after ${RETRY_AFTER_MS / 1000} s: resubscribing and resending`);
        try { await this.subscribe(); } catch { /* the resend may still get through */ }
        if (!this.pending.has(rid)) return;
        arm(REPLY_TIMEOUT_MS, () => {
          dbg(`✗ rid ${rid} gave up (${this.buf.length} B left without a newline)`);
          this.pending.delete(rid);
          reject(new Error("No reply from CarPi"));
        });
        send();
      });
      send();
    });
  }
}

// A stand-in CarPi that follows carpi_control.py, for trying the page without the car.
class DemoLink {
  constructor() {
    const catalog = [
      ["0C", "Engine speed", "rpm", "Engine", ["rpm"]], ["0B", "Manifold pressure", "kPa", "Air & boost", ["map_kpa"]],
      ["70", "Boost pressure", "kPa", "Air & boost", ["boost_cmd_kpa", "boost_act_kpa"]], ["04", "Calculated load", "%", "Engine", ["load_pct"]],
      ["0E", "Ignition timing", "°", "Engine", ["timing_deg"]], ["06", "Short-term fuel trim", "%", "Fueling", ["stft_pct"]],
      ["44", "Commanded lambda", "λ", "Fueling", ["lambda_cmd"]], ["34", "Lambda (wideband)", "λ", "Fueling", ["lambda", "o2s1_ma"]],
      ["23", "Fuel rail pressure", "kPa", "Fueling", ["rail_kpa"]], ["49", "Accelerator pedal", "%", "Driver", ["pedal_pct"]],
      ["11", "Throttle", "%", "Driver", ["throttle_pct"]], ["0D", "Vehicle speed", "km/h", "Driver", ["speed_kph"]],
      ["05", "Coolant temperature", "°C", "Temperatures", ["coolant_c"]], ["0F", "Intake air temperature", "°C", "Temperatures", ["iat_c"]],
      ["07", "Long-term fuel trim", "%", "Fueling", ["ltft_pct"]], ["42", "Module voltage", "V", "Other", ["volts"]],
      ["33", "Barometric pressure", "kPa", "Air & boost", ["baro_kpa"]], ["46", "Ambient temperature", "°C", "Temperatures", ["ambient_c"]],
      ["2F", "Fuel level", "%", "Other", ["fuel_pct"]], ["3C", "Catalyst temperature", "°C", "Temperatures", ["cat_temp_c"]],
      ["15", "Rear O2 sensor", "V", "Fueling", ["o2s2_v", "o2s2_trim_pct"]], ["56", "Long-term rear O2 trim", "%", "Fueling", ["lt_o2s2_trim_pct"]],
      ["43", "Absolute load", "%", "Engine", ["abs_load_pct"]], ["1F", "Engine run time", "s", "Other", ["run_time_s"]],
      ["2E", "Commanded EVAP purge", "%", "Fueling", ["purge_pct"]], ["03", "Fuel system status", "", "Fueling", ["fuel_status"]],
    ];
    const viewer = new Set(["0C", "0D", "06", "07", "05", "44", "70", "33"]);
    this.catalog = catalog.map(([id, label, unit, group, columns]) => ({ id, label, unit, group, columns, viewer: viewer.has(id) }));
    // ?demo=oil: pretend the oil-temperature identifier has been confirmed and added
    if (new URLSearchParams(location.search).get("demo") === "oil") {
      this.catalog.push({ id: "OI", label: "Oil temperature", unit: "°C", group: "Temperatures", columns: ["oil_c"], viewer: false });
    }
    const ids = this.catalog.map((c) => c.id);
    const w = (pairs) => Object.fromEntries(ids.filter((id) => pairs[id]).map((id) => [id, pairs[id]]));
    this.builtin = [
      { id: "default", name: "Full (default)", weights: Object.fromEntries(ids.map((id, i) => [id, i < 12 ? 12 : 1])) },
      { id: "fuel-trim", name: "Fuel trim study", weights: w({ "0C": 12, "0B": 12, "70": 4, "04": 6, "06": 12, "44": 12, "34": 12, "11": 4, "0D": 4, "05": 1, "0F": 1, "07": 6, "33": 1, "15": 1 }) },
      { id: "pulls", name: "Pulls (boost & timing)", weights: w({ "0C": 12, "0B": 6, "70": 12, "04": 12, "0E": 12, "06": 3, "44": 12, "34": 12, "23": 12, "49": 12, "11": 12, "0D": 6, "05": 1, "0F": 1, "07": 1, "33": 1 }) },
    ];
    this.user = [];
    this.active = "default";
    this.tag = "post-pcv";
    this.supported = ids.filter((id) => id !== "2F");
    this.started = Date.now() - 95000;
    this.booted = Date.now() - 412000;
    this.unplugged = new URLSearchParams(location.search).get("demo") === "unplugged";
    this.connected = false;
    this.name = "CarPi (demo)";
    this.onclose = null;
    // carpi_sync.py's state: backed up a couple of minutes ago (times in phone ms, not Pi uptime)
    this.upload = { auto: true, publish: true, state: "ok", waiting: 0, error: null,
      success: Date.now() - 140000, attempt: Date.now() - 20000 };
  }

  async connect() { await new Promise((r) => setTimeout(r, 400)); this.connected = true; this.engineOn = Date.now(); }
  disconnect() { this.connected = false; if (this.onclose) this.onclose(); }

  find(id) { return this.builtin.concat(this.user).find((p) => p.id === id); }

  status() {
    if (this.unplugged) return { state: "waiting", hz: DEFAULT_HZ, req_per_s: null };
    const preset = this.find(this.active);
    const elapsed = (Date.now() - this.started) / 1000;
    const est = estimate(preset.weights, VALUES_PER_S, DEFAULT_HZ);
    const rate = est.rows;
    return {
      state: "logging", drive: "2026-10-06/drive-171502.csv", elapsed_s: Math.round(elapsed),
      rows: Math.round(elapsed * rate), rows_per_s: +rate.toFixed(2),
      req_per_s: Math.round(rate * Math.ceil(est.perRow / 6)), per_request: 6,
      hz: DEFAULT_HZ, preset: { id: preset.id, name: preset.name },
      car: { mil: false, codes: 0, ready: 6, monitors: 7, not_ready: ["evap"], km_cleared: 1834, warmups: 41,
        misfires: [0, 0, 1, 0], misfires_avg: [0, 0, 0, 0], dtcs: [], pending: ["P2187"] },
      sensors: { gps: { state: "fix", sats: 9, hdop: 0.9 }, imu: { state: "aligned" }, clock: this.clockSource || "gps" },
    };
  }

  // Same shape as carpi_system.Sampler.snapshot(), with a bit of wobble so the page looks alive.
  live() {
    const j = (x, d) => +(x + (Math.random() - 0.5) * 2 * d).toFixed(1);
    const busy = !this.unplugged;
    const mhz = busy ? (Math.random() < 0.7 ? 1800 : 1500) : (Math.random() < 0.8 ? 600 : 1800);
    return {
      status: this.status(),
      sync: this.syncStatus(),
      beep: { on: this.beepOn !== false, buzzer: "found" },
      system: {
        cpu_temp_c: j(busy ? 54 : 47, 1.2), cpu_pct: j(busy ? 17 : 3, busy ? 5 : 1.5), cpu_mhz: mhz,
        cpu_max_mhz: 1800, cores: 4, load_1m: j(busy ? 0.62 : 0.08, 0.05), mem_pct: j(busy ? 23 : 18, 0.4),
        mem_total_mb: 1849, disk_free_gb: 22.71, disk_pct: 21.4,
        uptime_s: Math.round((Date.now() - this.booted) / 1000),
        throttle: { now: [], since_boot: busy ? [] : ["under-voltage"] }, age_s: j(0.9, 0.8),
      },
      obd: busy
        ? { iface: "can0", present: true, up: true, controller: "ERROR-ACTIVE", bitrate: 500000, tx_errors: 0,
            rx_errors: 0, rx_per_s: j(101, 3), last_frame_s: 0, verdict: "traffic" }
        : { iface: "can0", present: true, up: true, controller: "ERROR-ACTIVE", bitrate: 500000, tx_errors: 0,
            rx_errors: 0, rx_per_s: 0, last_frame_s: null, verdict: "quiet" },
    };
  }

  // Same shape as carpi_sync.Uploads.status(). With automatic uploads on, a run every 2 minutes.
  syncStatus() {
    const u = this.upload, now = Date.now();
    if (u.auto && u.state !== "uploading" && now - u.attempt >= 120000) {
      Object.assign(u, { state: "ok", waiting: 0, error: null, attempt: now, success: now });
    }
    const age = (t) => (t ? +((now - t) / 1000).toFixed(1) : null);
    return { set_up: true, auto: u.auto, publish: u.publish, state: u.state, waiting: u.waiting, error: u.error,
      last_success_age_s: age(u.success), last_attempt_age_s: age(u.attempt),
      next_try_s: u.auto ? Math.max(0, Math.round(120 - (now - u.attempt) / 1000)) : null };
  }

  // A cold start, sped up so the warm-up stages change within a few minutes. t = seconds running.
  sim(t) {
    const wob = (a) => (Math.random() - 0.5) * 2 * a;
    const driving = t > 45;
    const phase = Math.sin(t / 5);
    const boost = driving ? Math.max(0, 40 * phase + wob(4)) : 0;          // kPa over baro
    return {
      rpm: driving ? 1900 + 700 * phase + wob(60) : 1150 - Math.min(t, 40) * 8 + wob(20),
      speed_kph: driving ? Math.max(0, 55 + 25 * Math.sin(t / 9)) : 0,
      map_kpa: 35 + boost * 0.9 + (driving ? 30 : 0), boost_act_kpa: 98 + boost, boost_cmd_kpa: 98 + boost,
      load_pct: driving ? 35 + 30 * phase : 22, abs_load_pct: driving ? 40 + 30 * phase : 18,
      timing_deg: driving ? 14 + wob(4) : 2 + wob(1), stft_pct: wob(2), ltft_pct: driving ? 1.6 : 4.7,
      lambda: 1 + wob(0.01), lambda_cmd: 1, o2s1_ma: wob(0.05), rail_kpa: driving ? 13000 : 5700,
      pedal_pct: driving ? 25 + 15 * Math.max(0, phase) : 14.5, throttle_pct: driving ? 20 + 15 * Math.max(0, phase) : 3,
      coolant_c: Math.min(91, 8 + t * 0.35), oil_c: Math.min(96, 6 + t * 0.22),
      iat_c: 9 + t * 0.02, ambient_c: 4, cat_temp_c: 200 + t * 2, o2s2_v: 0.7, o2s2_trim_pct: 0,
      lt_o2s2_trim_pct: 0, volts: 14.2 + wob(0.1), baro_kpa: 98, fuel_pct: 41, run_time_s: t,
      purge_pct: driving ? 12 + wob(3) : 0, fuel_status: t < 40 ? 1 : 2,
      // GPS and motion sensor (carpi_sensors.py): the speedometer reads ~3 % high
      gps_speed_kph: driving ? Math.max(0, 55 + 25 * Math.sin(t / 9)) / 1.03 : 0, gps_alt_m: 285 + 12 * Math.sin(t / 40),
      gps_heading_deg: (t * 4) % 360, gps_sats: 9, gps_hdop: 0.9,
      accel_fwd_g: driving ? 0.079 * Math.cos(t / 9) + 0.12 * Math.max(0, phase) + wob(0.03) : wob(0.01),
      accel_side_g: driving ? 0.32 * Math.sin(t / 4) + wob(0.03) : wob(0.01), accel_up_g: wob(0.04),
      accel_peak_g: driving ? 0.38 + wob(0.05) : 0.02, yaw_dps: driving ? 9 * Math.sin(t / 4) : 0,
    };
  }

  // Same shape as carpi_control.Controller.live_values().
  liveValues(cols) {
    if (this.unplugged) return { state: "not_reading", values: {} };
    const preset = this.find(this.active);
    const top = Math.max(...Object.values(preset.weights));
    const sim = this.sim((Date.now() - this.engineOn) / 1000);
    const values = {};
    for (const c of this.catalog) {
      const w = preset.weights[c.id];
      if (!(w > 0) || !this.supported.includes(c.id)) continue;
      for (const col of c.columns) {
        if ((cols && !cols.includes(col)) || !(col in sim)) continue;
        const age = w >= top ? 0.05 + Math.random() * 0.1 : 0.1 + Math.random() * 1.5;
        values[col] = [+sim[col].toFixed(3), +age.toFixed(2)];
      }
    }
    for (const col of SENSOR_COLUMNS) {               // not catalog values: the logger adds them when fitted
      if ((!cols || cols.includes(col)) && col in sim) values[col] = [+sim[col].toFixed(3), +(0.05 + Math.random() * 0.1).toFixed(2)];
    }
    return { state: "logging", drive: "2026-10-30/drive-071502.csv", values };
  }

  state() {
    const presets = this.builtin.map((p) => ({ ...p, builtin: true }))
      .concat([...this.user].sort((a, b) => a.name.localeCompare(b.name)).map((p) => ({ ...p, builtin: false })));
    return { ...this.live(), presets, active: this.active, tag: this.tag, supported: this.supported,
      clock: { synced: false, source: this.clockSource || "gps", zone: this.zone || "UTC" } };
  }

  // ---- settings: same shapes as carpi_net.py / carpi_admin.py (made-up network names) ----
  get nets() {
    if (!this._nets) {
      this._nets = [
        { uuid: "11111111-2222-3333-4444-555555555555", name: "HomeNet", ssid: "HomeNet", priority: 10 },
        { uuid: "66666666-7777-8888-9999-aaaaaaaaaaaa", name: "PhoneSpot", ssid: "PhoneSpot", priority: 5 },
      ];
      this.activeNet = "HomeNet";
    }
    return this._nets;
  }

  netState() {
    const saved = [...this.nets].sort((a, b) => b.priority - a.priority)
      .map((n) => ({ ...n, active: n.ssid === this.activeNet }));
    const on = !!this.activeNet;
    return {
      wifi: { state: on ? "connected" : "disconnected", ssid: this.activeNet || null, signal: on ? 72 : null, ip: on ? "192.168.1.40" : null },
      saved, addresses: on ? { wlan0: ["192.168.1.40"] } : {}, hostname: "carpi",
    };
  }

  netRequest(cmd, args, fail) {
    const known = (uuid) => this.nets.find((n) => n.uuid === uuid) || fail("Unknown network id");
    switch (cmd) {
      case "net": return this.netState();
      case "net_scan": {
        const saved = new Set(this.nets.map((n) => n.ssid));
        return { nearby: [["HomeNet", 72, true], ["Neighbor 5G", 61, true], ["PhoneSpot", 55, true], ["Cafe Guest", 47, false]]
          .map(([ssid, signal, secured]) => ({ ssid, signal, secured, saved: saved.has(ssid) })) };
      }
      case "net_add": {
        const { ssid = "", password = "" } = args;
        if (!ssid || new TextEncoder().encode(ssid).length > 32) fail("Network name: 1 to 32 characters");
        if (password && (password.length < 8 || password.length > 63)) fail("Password: 8 to 63 characters, or empty for an open network");
        if (this.nets.some((n) => n.ssid === ssid)) fail(`"${ssid}" is already saved. Forget it first to change its password.`);
        const priority = Math.max(1, Math.min(...this.nets.map((n) => n.priority), 11) - 1);
        this.nets.push({ uuid: crypto.randomUUID(), name: ssid, ssid, priority });
        if (args.connect) setTimeout(() => { this.activeNet = ssid; }, 3000);
        return { ...this.netState(), added: ssid, connecting: !!args.connect };
      }
      case "net_forget": {
        const n = known(args.uuid);
        this._nets = this.nets.filter((x) => x !== n);
        if (this.activeNet === n.ssid) this.activeNet = this.nets.length ? this.nets[0].ssid : null;
        return this.netState();
      }
      case "net_priority":
        if (!Array.isArray(args.order)) fail("order: a list of network ids, most preferred first");
        args.order.forEach((uuid, i) => { known(uuid).priority = Math.max(1, 10 - i); });
        return this.netState();
      case "net_connect": {
        const n = known(args.uuid);
        setTimeout(() => { this.activeNet = n.ssid; }, 3000);
        return { ...this.netState(), connecting: true };
      }
      default: return null;
    }
  }

  async request(cmd, args = {}) {
    await new Promise((r) => setTimeout(r, 150));
    const fail = (error) => { throw new Error(error); };
    switch (cmd) {
      case "hello": return { ok: true, protocol: 8, catalog: this.catalog, max_weight: 20, ...this.state() };
      case "state": return { ok: true, ...this.state() };
      case "status": return { ok: true, ...this.live() };
      case "live": return { ok: true, live: this.liveValues(args.cols) };
      case "net": case "net_scan": case "net_add": case "net_forget": case "net_priority": case "net_connect":
        return { ok: true, ...this.netRequest(cmd, args, fail) };
      case "clock": {
        const set = (this.clockSource || "gps") === "none";
        if (set) this.clockSource = "phone";
        return { ok: true, clock: { synced: false, source: this.clockSource, pi_time_ms: Date.now(),
          zone: this.zone || "UTC", set,
          reason: set ? "set from the phone" : "already set from the GPS" } };
      }
      case "timezone": {                  // the demo Pi starts in UTC, so connecting shows the switch
        if (typeof args.zone !== "string" || !/^[A-Za-z0-9_+-]+(\/[A-Za-z0-9_+-]+)*$/.test(args.zone))
          fail("zone: a time zone name like America/New_York");
        const set = args.zone !== (this.zone || "UTC");
        this.zone = args.zone;
        return { ok: true, timezone: { zone: this.zone, set,
          reason: set ? "set from the phone" : "already this time zone" } };
      }
      case "upload": {
        const keys = ["auto", "publish"].filter((k) => k in args);
        if (!keys.length) fail("upload: give auto and/or publish (true or false)");
        for (const k of keys) if (typeof args[k] !== "boolean") fail(`upload: ${k} must be true or false`);
        for (const k of keys) this.upload[k] = args[k];
        return { ok: true, sync: this.syncStatus() };
      }
      case "beep": {                      // same shape as carpi_beep.Beeps.status()
        if (typeof args.on !== "boolean") fail("on: true or false");
        this.beepOn = args.on;
        return { ok: true, beep: { on: args.on, buzzer: "found" } };
      }
      case "beep_test": return { ok: true, beep: { on: this.beepOn !== false, buzzer: "found" }, started: true };
      case "upload_now": {
        const u = this.upload;
        Object.assign(u, { state: "uploading", error: null, attempt: Date.now() });
        setTimeout(() => Object.assign(u, { state: "ok", waiting: 0, success: Date.now() }), 2500);
        return { ok: true, sync: this.syncStatus(), started: true };
      }
      case "power":
        if (!["shutdown", "reboot"].includes(args.action)) fail('power: "shutdown" or "reboot"');
        setTimeout(() => this.disconnect(), 2000);          // the simulated Pi goes away
        return { ok: true, power: args.action, in_s: 2 };
      case "save": {
        const p = args.preset;
        if (!NAME_OK.test((p.name || "").trim())) fail("name: 1-32 letters, digits, spaces or . ( ) & + - _");
        const weights = Object.fromEntries(Object.entries(p.weights).filter(([, v]) => v > 0));
        if (!Object.keys(weights).length) fail("turn on at least one value");
        const id = p.id || slugify(p.name);
        if (this.builtin.some((b) => b.id === id)) fail(`'${p.name}' is built in; save it under another name`);
        this.user = this.user.filter((u) => u.id !== id).concat({ id, name: p.name.trim(), weights });
        if (args.activate) this.activate(id);
        return { ok: true, saved: id, ...this.state() };
      }
      case "delete":
        if (this.builtin.some((b) => b.id === args.id)) fail("built-in presets can't be deleted");
        if (args.id === this.active) fail("that preset is active; apply another one first");
        this.user = this.user.filter((u) => u.id !== args.id);
        return { ok: true, ...this.state() };
      case "activate":
        if (!this.find(args.id)) fail(`no preset '${args.id}'`);
        this.activate(args.id);
        return { ok: true, ...this.state() };
      case "tag":
        if (args.tag && !TAG_OK.test(args.tag)) fail("tag: one word, letters, digits, . _ - (max 32)");
        this.tag = args.tag;
        return { ok: true, ...this.state() };
      default: {                         // the Analysis tab's requests: analysis.js
        const r = this.analysisRequest && this.analysisRequest(cmd, args, fail);
        if (r) return r;
        fail(`unknown command '${cmd}'`);
      }
    }
  }

  activate(id) {
    if (id !== this.active) this.started = Date.now();     // the logger starts a new file
    this.active = id;
  }
}

function slugify(name) {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 32) || "preset";
}

// ---------- rates ----------

// Rows per second and per-value reads per second for a set of weights. The logger can read about
// valuesPerS values a second (speed()); a row costs one read per value due on it; rows are capped at hz.
function estimate(weights, valuesPerS, hz) {
  const ws = Object.values(weights).filter((w) => w > 0);
  if (!ws.length) return { rows: 0, perRow: 0, rate: () => 0 };
  const top = Math.max(...ws);
  const perRow = ws.reduce((a, w) => a + w / top, 0);
  const rows = Math.min(hz, valuesPerS / perRow);
  return { rows, perRow, rate: (w) => (w > 0 ? rows * w / top : 0) };
}

function fmtRate(r) {
  if (!r) return "off";
  if (r >= 1) return `${r >= 9.95 ? r.toFixed(0) : r.toFixed(1)}/s`;
  return `every ${(1 / r).toFixed(1)} s`;
}

function fmtDuration(s) {
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  const mm = h ? String(m).padStart(2, "0") : m;
  return `${h ? h + ":" : ""}${mm}:${String(sec).padStart(2, "0")}`;
}

// ---------- app ----------

const app = {
  link: null, catalog: [], maxWeight: 20, presets: [], active: null, tag: "", supported: null,
  status: { state: "unknown" }, open: null, editing: null, dirty: false, timer: null,
  system: null, obd: null, lastReply: 0, rtt: null,
  tab: ["home", "live", "analysis", "settings"].includes(store("carpi.tab")) ? store("carpi.tab") : "dash",
  net: null, nearby: [], netErr: null, netFastUntil: 0, clock: null, sync: null, syncBusy: false,
  protocol: null, liveTimer: null, live: null, liveHist: {}, liveOpen: new Set(), warmHist: [], gHist: [], gPeak: 0,
  liveSel: Array.isArray(store("carpi.live")) ? store("carpi.live") : null,   // null: the defaults
  units: { temp: "C", speed: "mph", ...(store("carpi.units") || {}) },
};

// How many values a second the logger can read, and its row cap. With several values per request
// (the Pi's per_request, Dec 2026 on) it's VALUES_PER_S; one at a time, the requests a second it
// last managed (req_per_s), since each request was one value.
function speed() {
  const s = app.status || {};
  const hz = s.hz || store("carpi.hz") || DEFAULT_HZ;
  const perRequest = s.per_request || store("carpi.per_request") || (hz >= 20 ? 6 : 1);
  const valuesPerS = perRequest > 1 ? VALUES_PER_S
    : s.req_per_s || store("carpi.req_per_s") || DEFAULT_REQ_PER_S;
  return { valuesPerS, hz };
}

function applyState(msg) {
  if (msg.catalog) app.catalog = msg.catalog;
  if (msg.max_weight) app.maxWeight = msg.max_weight;
  if ("protocol" in msg) app.protocol = msg.protocol;
  if ("clock" in msg) app.clock = msg.clock;
  if ("sync" in msg) { if (!app.syncBusy) app.sync = msg.sync; }    // a reply on its way wins
  else if ("protocol" in msg) app.sync = null;                       // a Pi without uploads (protocol < 5)
  if ("beep" in msg) { if (!app.beepBusy) app.beep = msg.beep; }
  else if ("protocol" in msg) app.beep = null;                       // a Pi without beeps (protocol < 8)
  if (msg.presets) app.presets = msg.presets;
  if ("active" in msg) app.active = msg.active;
  if ("tag" in msg) app.tag = msg.tag;
  if ("supported" in msg) app.supported = msg.supported;
  app.lastReply = performance.now();
  if ("system" in msg) app.system = msg.system;
  if ("obd" in msg) app.obd = msg.obd;
  if (msg.status) {
    app.status = msg.status;
    if (msg.status.req_per_s) store("carpi.req_per_s", msg.status.req_per_s);
    if (msg.status.hz) store("carpi.hz", msg.status.hz);
    if (msg.status.per_request) store("carpi.per_request", msg.status.per_request);
  }
  // A status poll redraws only the status card: rebuilding the list mid-tap would eat the tap.
  if (msg.presets) render();
  else { renderConn(false); renderStatus(); renderDash(); renderLive(); renderAnalysisIfLoaded(); renderSettings(); }
}

function toast(text, error = false) {
  const el = $("#toast");
  el.textContent = text;
  el.classList.toggle("error", error);
  el.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => { el.hidden = true; }, error ? 5000 : 2500);
}

function confirmBox(text, yes = "OK") {
  const dlg = $("#confirm");
  $("#confirm-text").textContent = text;
  $("#confirm-yes").textContent = yes;
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "yes"), { once: true });
    dlg.returnValue = "";
    dlg.showModal();
  });
}

async function call(cmd, args) {
  try {
    const msg = await app.link.request(cmd, args);
    applyState(msg);
    return msg;
  } catch (e) {
    toast(e.message, true);
    return null;
  }
}

function logging() { return app.status && app.status.state === "logging"; }

async function confirmApply(name) {
  if (!logging()) return true;
  return confirmBox(`A drive is being logged. Applying "${name}" closes the current file and starts a new one now.`, "Apply");
}

// ---------- connection ----------

async function connect(demo = false) {
  if (app.link && app.link.connected) { app.link.disconnect(); return; }
  if (!app.link || demo) {
    app.link = demo ? new DemoLink() : new BleLink();
    app.link.onclose = () => { stopPolling(); renderConn(); };
  }
  app.rtt = null;
  app.lastReply = 0;                     // nothing from this link yet
  $("#demo-note").hidden = !(app.link instanceof DemoLink);
  setPill("busy", "Connecting…");
  try {
    await app.link.connect();
    const t0 = performance.now();
    const hello = await app.link.request("hello");
    app.rtt = performance.now() - t0;
    applyState(hello);
    // The Pi has no battery-backed clock: if it hasn't synced over the internet, offer it ours
    // (carpi_admin.py only takes it when it's later than the Pi's own time).
    if (hello.protocol >= 3 && hello.clock && !hello.clock.synced && hello.clock.source !== "gps") {
      try {
        const r = await app.link.request("clock", { now_ms: Date.now() });
        app.clock = { ...app.clock, synced: r.clock.synced, source: r.clock.source };
      } catch { /* best effort: the Settings tab has a button too */ }
    }
    // Drive names use the Pi's local time: match its time zone to this phone's (protocol 4).
    const zone = phoneZone();
    if (hello.protocol >= 4 && zone && app.clock && zone !== app.clock.zone) {
      try {
        const r = await app.link.request("timezone", { zone });
        app.clock = { ...app.clock, zone: r.timezone.zone };
        if (r.timezone.set) toast(`Pi time zone set to ${r.timezone.zone}`);
      } catch (e) { toast(e.message, true); }
    }
  } catch (e) {
    if (e.name !== "NotFoundError") toast(friendly(e), true);   // NotFoundError = chooser cancelled
  }
  // Still linked even if that first request got no reply (it happens on the first connection
  // after pairing): keep polling, and the poller retries "hello" until one gets through.
  if (app.link.connected) startPolling();
  renderConn();
  renderDash();
}

function phoneZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch { return ""; }
}

function friendly(e) {
  if (e.name === "SecurityError") return "Bluetooth needs this page over HTTPS.";
  if (e.name === "NetworkError") return "Couldn't reach CarPi. Is the car on and the Pi booted?";
  if (/auth|encrypt|pair/i.test(e.message)) return "Pairing needed: run carpi_ble.py --pair on the Pi, then connect again.";
  return e.message;
}

function startPolling() {
  stopPolling();
  let inFlight = false;
  app.timer = setInterval(async () => {
    if (document.hidden || !app.link.connected || app.editing || inFlight) return;
    inFlight = true;                     // a slow reply must not stack up requests behind it
    const t0 = performance.now();
    try {
      const msg = await app.link.request(app.catalog.length ? "status" : "hello");
      app.rtt = performance.now() - t0;
      applyState(msg);
    } catch { /* next tick */ } finally { inFlight = false; }
  }, STATUS_EVERY_MS);
  startLive();
}

function stopPolling() { clearInterval(app.timer); app.timer = null; stopLive(); }

function setPill(kind, text) {
  const pill = $("#conn-pill");
  pill.classList.toggle("on", kind === "on");
  pill.classList.toggle("busy", kind === "busy");
  $("#conn-text").textContent = text;
}

// ---------- rendering ----------

function render() {
  renderConn();
  renderStatus();
  renderPresets();
  renderDash();
  renderLive();
  renderAnalysisIfLoaded();
  renderSettings();
}

// analysis.js loads after this file, and render() runs at startup before it has.
function renderAnalysisIfLoaded() {
  if (typeof renderAnalysis === "function") renderAnalysis();
}

function renderConn(withList = true) {
  const on = !!(app.link && app.link.connected);
  setPill(on ? "on" : "off", on ? app.link.name : (app.link ? "Disconnected" : "Not connected"));
  $("#connect").textContent = on ? "Disconnect" : (app.link ? "Reconnect" : "Connect");
  $("#connect").classList.toggle("primary", !on);
  for (const el of ["#tag-input", "#tag-save", "#new-preset"]) $(el).disabled = !on;
  if (!on && withList) renderPresets();
  if (!on) { renderDash(); renderLive(); renderAnalysisIfLoaded(); renderSettings(); }
}

function presetName(id) {
  const p = app.presets.find((x) => x.id === id);
  return p ? p.name : id;
}

function renderStatus() {
  const s = app.status || {};
  const line = $("#state-line"), sub = $("#state-sub");
  if (!app.link || !app.link.connected) {
    line.textContent = app.link ? "Not connected" : "Connect to see what CarPi is doing.";
    sub.textContent = "";
  } else if (s.state === "logging") {
    line.textContent = `Logging · ${fmtDuration(s.elapsed_s || 0)} · ${(s.rows || 0).toLocaleString()} rows`;
    const parts = [s.preset ? s.preset.name : presetName(app.active)];
    if (s.rows_per_s) parts.push(`${s.rows_per_s.toFixed(1)} rows/s`);
    if (s.drive) parts.push(s.drive);
    sub.textContent = parts.join(" · ");
  } else {
    line.textContent = STATES[s.state] || STATES.unknown;
    sub.textContent = app.active ? `Next drive: ${presetName(app.active)}` : "";
  }
  const input = $("#tag-input");
  if (document.activeElement !== input) input.value = app.tag || "";
}

function presetMeta(p) {
  const n = Object.keys(p.weights).length;
  const { valuesPerS, hz } = speed();
  const est = estimate(usable(p.weights), valuesPerS, hz);
  return `${n} value${n === 1 ? "" : "s"} · ≈ ${est.rows.toFixed(1)} rows/s`;
}

function usable(weights) {
  if (!app.supported) return weights;
  return Object.fromEntries(Object.entries(weights).filter(([id]) => app.supported.includes(id)));
}

function renderPresets() {
  const on = !!(app.link && app.link.connected);
  const ul = $("#presets");
  if (!app.presets.length) {
    ul.innerHTML = `<li class="sub">${on ? "No presets." : "Connect to load presets from CarPi."}</li>`;
    return;
  }
  ul.innerHTML = app.presets.map((p) => {
    const active = p.id === app.active;
    const open = p.id === app.open;
    const badges = (active ? `<span class="badge active">Active</span>` : "") + (p.builtin ? `<span class="badge">Built-in</span>` : "");
    const actions = open ? `<div class="actions">
        <button class="btn primary small" data-act="apply" ${active || !on ? "disabled" : ""}>Apply</button>
        ${p.builtin ? "" : `<button class="btn small" data-act="edit" ${on ? "" : "disabled"}>Edit</button>`}
        <button class="btn small" data-act="copy" ${on ? "" : "disabled"}>Copy</button>
        ${p.builtin ? "" : `<button class="btn small danger" data-act="delete" ${active || !on ? "disabled" : ""}>Delete</button>`}
      </div>` : "";
    return `<li class="preset${active ? " active" : ""}" data-id="${esc(p.id)}">
      <button class="head" type="button" aria-expanded="${open}">
        <span><span class="name">${esc(p.name)}</span><br><span class="meta">${presetMeta(p)}</span></span>
        <span class="badges">${badges}</span>
      </button>${actions}</li>`;
  }).join("");
}

// ---------- preset actions ----------

$("#presets").addEventListener("click", async (e) => {
  const li = e.target.closest(".preset");
  if (!li) return;
  const p = app.presets.find((x) => x.id === li.dataset.id);
  const act = e.target.closest("[data-act]");
  if (!act) {
    app.open = app.open === p.id ? null : p.id;
    renderPresets();
    return;
  }
  switch (act.dataset.act) {
    case "apply":
      if (await confirmApply(p.name) && await call("activate", { id: p.id })) toast(`Applied "${p.name}"`);
      break;
    case "edit": openEditor(p, false); break;
    case "copy": openEditor(p, true); break;
    case "delete":
      if (await confirmBox(`Delete "${p.name}"? Drives already logged with it are kept.`, "Delete")
          && await call("delete", { id: p.id })) toast(`Deleted "${p.name}"`);
      break;
  }
});

$("#tag-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const tag = $("#tag-input").value.trim();
  if (tag && !TAG_OK.test(tag)) { toast("Tag: one word, letters, digits, . _ -", true); return; }
  if (await call("tag", { tag })) toast(tag ? `New drives tagged "${tag}"` : "Tag cleared");
});

$("#new-preset").addEventListener("click", () => openEditor(null, false));
$("#connect").addEventListener("click", () => connect(app.link instanceof DemoLink));
$("#demo-btn").addEventListener("click", () => { $("#no-bt").hidden = true; connect(true); });

// ---------- editor ----------

function openEditor(preset, copy) {
  const weights = preset ? { ...preset.weights } : {};
  let name = preset ? preset.name : "";
  if (copy) name = `Copy of ${name}`.slice(0, 32);
  app.editing = { id: preset && !copy ? preset.id : null, weights, original: name };
  app.dirty = false;
  $("#editor-title").textContent = app.editing.id ? "Edit preset" : "New preset";
  $("#preset-name").value = name;
  buildValues();
  $("#home").hidden = true;
  $(".tabs").hidden = true;
  $("#editor").hidden = false;
  window.scrollTo(0, 0);
}

async function closeEditor(force = false) {
  if (!force && app.dirty && !await confirmBox("Discard your changes to this preset?", "Discard")) return;
  app.editing = null;
  $("#editor").hidden = true;
  $(".tabs").hidden = false;
  $("#home").hidden = false;
  render();
}

function buildValues() {
  const groups = [];
  for (const c of app.catalog) {
    let g = groups.find((x) => x.name === c.group);
    if (!g) groups.push(g = { name: c.group, items: [] });
    g.items.push(c);
  }
  $("#values").innerHTML = groups.map((g) => `<div class="group"><h3>${esc(g.name)}</h3>${g.items.map((c) => {
    const na = app.supported && !app.supported.includes(c.id);
    const w = app.editing.weights[c.id] || 0;
    return `<div class="value${na ? " na" : ""}${w ? "" : " off"}" data-id="${c.id}">
      <div class="top-line">
        <span><span class="label">${esc(c.label)}</span><span class="unit">${esc(c.unit)}</span></span>
        <span class="rate"></span>
      </div>
      ${na ? `<div class="na-note">Not reported by this car</div>` : ""}
      <div class="slider">
        <input type="range" min="0" max="${app.maxWeight}" step="1" value="${w}" aria-label="${esc(c.label)} weight">
        <output>${w}</output>
      </div></div>`;
  }).join("")}</div>`).join("");
  updateRates();
}

function updateRates() {
  const { valuesPerS, hz } = speed();
  const w = app.editing.weights;
  const est = estimate(usable(w), valuesPerS, hz);
  for (const row of document.querySelectorAll("#values .value")) {
    const id = row.dataset.id;
    const na = app.supported && !app.supported.includes(id);
    row.querySelector(".rate").textContent = na && w[id] ? "skipped" : fmtRate(est.rate(na ? 0 : w[id] || 0));
    row.classList.toggle("off", !w[id]);
  }
  const on = Object.keys(w).filter((id) => w[id] > 0);
  const missing = app.catalog.filter((c) => c.viewer && !w[c.id]).map((c) => c.label.toLowerCase());
  $("#summary").innerHTML = on.length
    ? `<strong>${on.length} value${on.length === 1 ? "" : "s"}</strong> · ≈ ${est.rows.toFixed(1)} rows/s · ${est.perRow.toFixed(1)} requests per row`
      + (missing.length ? `<span class="warn">Without ${esc(missing.join(", "))}, these drives won't open in the public viewer (the local analyzer is fine).</span>` : "")
    : `<strong>Nothing selected.</strong> Turn on at least one value.`;
}

$("#values").addEventListener("input", (e) => {
  if (e.target.type !== "range") return;
  const row = e.target.closest(".value");
  const w = Number(e.target.value);
  if (w) app.editing.weights[row.dataset.id] = w; else delete app.editing.weights[row.dataset.id];
  row.querySelector("output").textContent = w;
  app.dirty = true;
  updateRates();
});

$("#preset-name").addEventListener("input", () => { app.dirty = true; });

document.querySelector(".quick").addEventListener("click", (e) => {
  const fill = e.target.dataset.fill;
  if (fill === undefined) return;
  const def = app.presets.find((p) => p.id === "default");
  app.editing.weights = fill === "default" && def ? { ...def.weights } : {};
  app.dirty = true;
  buildValues();
});

$("#editor-close").addEventListener("click", () => closeEditor());

async function save(activate) {
  const name = $("#preset-name").value.trim();
  if (!NAME_OK.test(name)) { toast("Name: 1-32 letters, digits, spaces or . ( ) & + - _", true); $("#preset-name").focus(); return; }
  const weights = Object.fromEntries(Object.entries(app.editing.weights).filter(([, w]) => w > 0));
  if (!Object.keys(weights).length) { toast("Turn on at least one value", true); return; }
  const id = app.editing.id || slugify(name);
  if (!app.editing.id && app.presets.some((p) => p.id === id)) {
    const other = app.presets.find((p) => p.id === id);
    if (other.builtin) { toast(`"${other.name}" is built in; pick another name`, true); return; }
    if (!await confirmBox(`Replace the saved preset "${other.name}"?`, "Replace")) return;
  }
  const willApply = activate || id === app.active;     // saving the active preset applies it too
  if (willApply && !await confirmApply(name)) return;
  const msg = await call("save", { preset: { id: app.editing.id || undefined, name, weights }, activate });
  if (!msg) return;
  toast(willApply ? `Saved and applied "${name}"` : `Saved "${name}"`);
  app.open = msg.saved;
  closeEditor(true);
}

$("#save").addEventListener("click", () => save(false));
$("#save-apply").addEventListener("click", () => save(true));

// ---------- dashboard ----------

function showTab(tab) {
  app.tab = tab;
  store("carpi.tab", tab);
  for (const t of ["dash", "live", "analysis", "home", "settings"]) {
    $(`#${t}`).hidden = tab !== t;
    $(`#tab-${t}`).setAttribute("aria-selected", String(tab === t));
  }
  $("#page-title").textContent = { dash: "Dashboard", live: "Live", analysis: "Analysis", home: "Logging", settings: "Settings" }[tab];
  if (tab === "dash") renderDash();
  if (tab === "live") renderLive();
  if (tab === "analysis") renderAnalysisIfLoaded();
  if (tab === "settings") { netLast = -Infinity; renderSettings(); }   // refresh on the next tick
}

function chip(el, kind, text, live = false) {
  el.className = `chip${kind ? " " + kind : ""}${live ? " live" : ""}`;
  el.textContent = text;
}

const num = (v) => typeof v === "number" && Number.isFinite(v);
const fix = (v, d = 0) => (num(v) ? v.toFixed(d) : "—");

function ago(s) {
  if (!num(s)) return "never";
  if (s < 1.5) return "just now";
  if (s < 90) return `${Math.round(s)} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  return `${(s / 3600).toFixed(1)} h ago`;
}

function fmtUptime(s) {
  if (!num(s)) return "—";
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}

function connected() { return !!(app.link && app.link.connected); }

function renderLink() {
  const on = connected();
  const card = $("#link-card");
  card.classList.toggle("is-off", !on);
  $("#dash-hint").hidden = on;
  if (!on) {
    chip($("#link-chip"), app.link ? "crit" : "", app.link ? "Lost" : "Offline");
    $("#link-line").textContent = app.link ? "Disconnected" : "Not connected";
    $("#link-sub").textContent = app.link ? "Tap Reconnect. The Pi may have lost power (ignition off)." : "Tap Connect and pick CarPi.";
    return;
  }
  const since = app.lastReply ? (performance.now() - app.lastReply) / 1000 : null;
  const stale = since === null || since * 1000 > STALE_MS;
  chip($("#link-chip"), stale ? "warn" : "ok", stale ? "No reply" : "Live", !stale);
  setPill(stale ? "busy" : "on", stale ? "No reply" : app.link.name);
  $("#link-line").textContent = stale ? "Connected, not responding" : `Connected to ${app.link.name}`;
  const parts = [`last reply ${ago(since)}`];
  if (num(app.rtt)) parts.push(`round trip ${Math.round(app.rtt)} ms`);
  parts.push(`updates every ${STATUS_EVERY_MS / 1000} s`);
  $("#link-sub").textContent = parts.join(" · ");
}

// obd.verdict (carpi_system.py) + the logger's state -> [chip kind, chip text, headline, detail]
function carSummary() {
  const o = app.obd, s = app.status || {};
  const engine = {
    logging: "Engine running, logging",
    detecting: "Car awake, looking for the engine",
    ignition_off: "Car awake, engine off",
    waiting: "Car awake, logger waiting for the engine",
    offline: "Logger isn't running",
  }[s.state] || "Logger status unknown";
  if (!o) {      // a Pi running the older carpi_ble.py: only the logger's view
    return s.state === "logging" ? ["ok", "Plugged in", "Engine running, logging", "Update carpi_ble.py on the Pi for OBD link details."]
      : ["", "Unknown", STATES[s.state] || STATES.unknown, "Update carpi_ble.py on the Pi for OBD link details."];
  }
  switch (o.verdict) {
    case "traffic": return ["ok", "Plugged in", engine, "CAN traffic from the car's gateway: the OBD-II cable is connected."];
    case "quiet": return ["warn", "No traffic", "Not seeing the car", "No CAN frames: the OBD-II cable is unplugged, or the car is asleep."];
    case "checking": return ["", "Checking", "Checking the OBD-II link…", "Needs two readings, about 2 seconds."];
    case "down": return ["crit", "can0 down", "CAN interface is down", "can0.service didn't bring it up: sudo systemctl restart can0"];
    case "bus_off": return ["crit", "Bus-off", "CAN bus error (bus-off)", "The controller gave up after too many errors. Check CAN-H / CAN-L and the 500 kbps bitrate."];
    case "no_interface": return ["crit", "No CAN HAT", "CAN HAT not found", "can0 doesn't exist: check the HAT and the mcp2515 overlay in config.txt."];
    default: return ["", "Unknown", "OBD-II link unknown", o.error || ""];
  }
}

// The car's own health from the logger (carpi_logger.CarHealth.summary): light, monitors, misfires
const MONITOR_NAMES = { misfire: "misfire", fuel_system: "fuel system", components: "components",
  catalyst: "catalyst", heated_catalyst: "heated catalyst", evap: "EVAP", secondary_air: "secondary air",
  ac: "A/C", o2_sensor: "O2 sensor", o2_heater: "O2 heater", egr_vvt: "EGR/VVT" };

// Trouble codes: the standard (SAE J2012) wording for the generic codes most likely on this engine,
// including the two a PCV / intake leak sets (P2187, P2279). Others get their family.
const DTC_TEXT = {
  P0010: "Camshaft position actuator circuit (bank 1)", P0011: "Camshaft timing over-advanced (bank 1)",
  P0016: "Crankshaft/camshaft position correlation (bank 1)", P0030: "O2 sensor heater circuit (bank 1, sensor 1)",
  P0068: "MAP/MAF to throttle position correlation", P0087: "Fuel rail pressure too low",
  P0088: "Fuel rail pressure too high", P0101: "MAF sensor range/performance",
  P0106: "MAP sensor range/performance", P0111: "Intake air temperature sensor range/performance",
  P0121: "Throttle position sensor A range/performance", P0128: "Coolant below thermostat regulating temperature",
  P0130: "O2 sensor circuit (bank 1, sensor 1)", P0136: "O2 sensor circuit (bank 1, sensor 2)",
  P0171: "System too lean (bank 1)", P0172: "System too rich (bank 1)",
  P0234: "Turbo overboost", P0299: "Turbo underboost",
  P0300: "Random/multiple cylinder misfire", P0301: "Cylinder 1 misfire", P0302: "Cylinder 2 misfire",
  P0303: "Cylinder 3 misfire", P0304: "Cylinder 4 misfire", P0325: "Knock sensor 1 circuit (bank 1)",
  P0335: "Crankshaft position sensor A circuit", P0340: "Camshaft position sensor A circuit (bank 1)",
  P0420: "Catalyst efficiency below threshold (bank 1)", P0441: "EVAP system incorrect purge flow",
  P0442: "EVAP system small leak", P0455: "EVAP system large leak", P0456: "EVAP system very small leak",
  P0506: "Idle rpm lower than expected", P0507: "Idle rpm higher than expected",
  P0562: "System voltage low", P0563: "System voltage high", P0606: "Engine computer processor fault",
  P2004: "Intake manifold runner stuck open (bank 1)", P2015: "Intake manifold runner position sensor range (bank 1)",
  P2096: "Post-catalyst fuel trim too lean (bank 1)", P2097: "Post-catalyst fuel trim too rich (bank 1)",
  P2187: "System too lean at idle (bank 1)", P2188: "System too rich at idle (bank 1)",
  P2279: "Intake air system leak", P2293: "Fuel pressure regulator 2 performance",
  U0100: "Lost communication with the engine computer",
};
const DTC_FAMILY = { 0: "fuel and air metering", 1: "fuel and air metering", 2: "fuel and air metering (injectors)",
  3: "ignition or misfire", 4: "emission controls", 5: "speed, idle control and inputs",
  6: "computer and outputs", 7: "transmission", 8: "transmission", 9: "transmission", A: "hybrid system" };

function dtcText(code) {
  if (DTC_TEXT[code]) return DTC_TEXT[code];
  const [kind, d1, d2] = code;
  if (kind === "P" && (d1 === "1" || d1 === "3")) return "VW/Audi-specific code: look it up";
  if (kind === "P" && d1 === "2" && d2 === "A") return `${code.slice(0, 3)}xx: O2 sensors`;   // P0Axx is hybrid, P2Axx isn't
  if (kind === "P") return `${code.slice(0, 3)}xx: ${DTC_FAMILY[d2] || "powertrain"}`;
  return { C: "chassis code (brakes, suspension, steering)", B: "body code (airbags, comfort)",
    U: "network code (modules not talking)" }[kind] || "";
}

function misfireText(counts, avg) {
  const hits = (xs) => (xs || []).map((n, i) => [i + 1, n]).filter(([, n]) => num(n) && n > 0);
  const now = hits(counts).map(([cyl, n]) => `cyl ${cyl}: ${n}`).join(", ") || "none";
  const past = hits(avg).map(([cyl, n]) => `cyl ${cyl} ${n}`).join(", ") || "0";
  return `${now} this drive · 10-drive avg ${past}`;
}

function carHealthRows(c) {
  if (!c) return [];
  const rows = [];
  if (typeof c.mil === "boolean") {
    const codes = num(c.codes) ? ` · ${c.codes} code${c.codes === 1 ? "" : "s"}` : "";
    rows.push(["Check engine", `${c.mil ? "ON" : "off"}${codes}`]);
  }
  for (const code of c.dtcs || []) rows.push(["Stored code", `${code} · ${dtcText(code)}`]);
  for (const code of c.pending || []) rows.push(["Pending code", `${code} · ${dtcText(code)}`]);
  if (num(c.monitors) && c.monitors > 0) {
    const waiting = (c.not_ready || []).map((m) => MONITOR_NAMES[m] || m).join(", ");
    rows.push(["Monitors", `${c.ready} of ${c.monitors} ready${waiting ? ` (${waiting} not yet)` : ""}`]);
  }
  if (num(c.km_cleared)) {
    const dist = app.units.speed === "mph" ? `${Math.round(c.km_cleared * 0.621371).toLocaleString()} mi`
      : `${c.km_cleared.toLocaleString()} km`;
    rows.push(["Since codes cleared", `${dist}${num(c.warmups) ? ` · ${c.warmups} warm-ups` : ""}`]);
  }
  if (Array.isArray(c.misfires)) rows.push(["Misfires", misfireText(c.misfires, c.misfires_avg)]);
  return rows;
}

function renderCar() {
  const on = connected();
  $("#car-card").classList.toggle("is-off", !on);
  if (!on || !app.lastReply) {
    chip($("#car-chip"), "", "—");
    $("#car-line").textContent = "—";
    $("#car-sub").textContent = on ? "Waiting for the first reading." : "Connect to see the OBD-II link and the logger.";
    $("#car-kv").innerHTML = "";
    return;
  }
  const [kind, label, line, sub] = carSummary();
  const s = app.status || {}, o = app.obd || {};
  if (s.car && s.car.mil) chip($("#car-chip"), "warn", "Check engine", false);
  else chip($("#car-chip"), kind, label, kind === "ok");
  $("#car-line").textContent = line;
  $("#car-sub").textContent = sub;
  const rows = [];
  if (app.obd) {
    rows.push(["CAN", [o.iface, o.controller ? o.controller.toLowerCase() : null, num(o.bitrate) ? `${o.bitrate / 1000} kbps` : null].filter(Boolean).join(" · ") || "—"]);
    const last = num(o.last_frame_s) ? `last ${ago(o.last_frame_s)}` : "none since the Pi started";
    rows.push(["Frames", num(o.rx_per_s) && o.rx_per_s > 0 ? `${o.rx_per_s.toFixed(o.rx_per_s < 10 ? 1 : 0)}/s · ${last}` : last]);
    if ((o.tx_errors || 0) + (o.rx_errors || 0) > 0) rows.push(["Errors", `tx ${o.tx_errors} · rx ${o.rx_errors}`]);
  }
  if (s.state === "logging") {
    rows.push(["Drive", `${fmtDuration(s.elapsed_s || 0)} · ${(s.rows || 0).toLocaleString()} rows${num(s.rows_per_s) ? ` · ${s.rows_per_s.toFixed(1)}/s` : ""}`]);
    if (s.drive) rows.push(["File", s.drive]);
  }
  rows.push(...carHealthRows(s.car));
  rows.push(["Preset", s.preset ? s.preset.name : (app.active ? presetName(app.active) : "—")]);
  rows.push(["Tag", app.tag || "none"]);
  if (app.sync) rows.push(["Upload", syncSummary(app.sync)[2] + (app.sync.publish === false ? " · private" : "")]);
  $("#car-kv").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
}

// [label, value html, unit, sub text, meter 0..1 or null, level]
function piTiles(y) {
  const level = (v, warn, crit) => (!num(v) ? "" : v >= crit ? "crit" : v >= warn ? "warn" : "");
  return [
    ["CPU temp", fix(y.cpu_temp_c, 1), "°C", "throttles at 80 °C", num(y.cpu_temp_c) ? y.cpu_temp_c / 85 : null, level(y.cpu_temp_c, 70, 80)],
    ["CPU load", fix(y.cpu_pct, 0), "%", num(y.load_1m) ? `avg ${y.load_1m.toFixed(2)}${y.cores ? ` · ${y.cores} cores` : ""}` : "", num(y.cpu_pct) ? y.cpu_pct / 100 : null, level(y.cpu_pct, 75, 95)],
    ["Clock", fix(y.cpu_mhz, 0), "MHz", num(y.cpu_max_mhz) ? `max ${y.cpu_max_mhz.toFixed(0)} MHz` : "", num(y.cpu_mhz) && num(y.cpu_max_mhz) ? y.cpu_mhz / y.cpu_max_mhz : null, ""],
    ["Memory", fix(y.mem_pct, 0), "%", num(y.mem_total_mb) ? `of ${(y.mem_total_mb / 1024).toFixed(1)} GB` : "", num(y.mem_pct) ? y.mem_pct / 100 : null, level(y.mem_pct, 80, 92)],
    ["SD card", fix(y.disk_free_gb, 1), "GB free", num(y.disk_pct) ? `${y.disk_pct.toFixed(0)}% used` : "", num(y.disk_pct) ? y.disk_pct / 100 : null, level(y.disk_pct, 85, 95)],
    ["Uptime", esc(fmtUptime(y.uptime_s)), "", "since power-on", null, ""],
  ];
}

function renderPi() {
  const on = connected() && app.system && !app.system.error;
  $("#pi-card").classList.toggle("is-off", !on);
  const y = on ? app.system : {};
  $("#pi-tiles").innerHTML = piTiles(y).map(([k, v, unit, sub, meter, lvl]) => `
    <div class="tile${lvl ? " " + lvl : ""}">
      <div class="k">${esc(k)}</div>
      <div class="v">${v}${unit ? `<small>${esc(unit)}</small>` : ""}</div>
      ${meter === null ? "" : `<div class="meter" aria-hidden="true"><i style="width:${Math.max(0, Math.min(1, meter)) * 100}%"></i></div>`}
      <div class="s">${esc(sub)}</div>
    </div>`).join("");
  const power = $("#pi-power");
  const t = y.throttle;
  let kind = "", text = "";
  if (!connected()) text = "";
  else if (app.system && app.system.error) { kind = "warn"; text = `Pi readings failed: ${app.system.error}`; }
  else if (!app.system) text = "Update carpi_ble.py on the Pi to see its readings.";
  else if (!t) text = "Power and throttling flags aren't available on this Pi.";
  else if (t.now.length) { kind = "crit"; text = `Now: ${t.now.join(", ")}. The car's USB port may not supply 5 V / 3 A.`; }
  else if (t.since_boot.length) { kind = "warn"; text = `Since boot: ${t.since_boot.join(", ")}. Fine right now.`; }
  else { kind = "ok"; text = "Power OK: no under-voltage or throttling since boot."; }
  power.className = `power${kind ? " " + kind : ""}`;
  power.textContent = text;
  const lvls = piTiles(y).map((x) => x[5]);
  const worst = (t && t.now.length) || lvls.includes("crit") ? "crit" : lvls.includes("warn") || (t && t.since_boot.length) ? "warn" : "ok";
  chip($("#pi-chip"), on ? worst : "", on ? { ok: "Healthy", warn: "Check", crit: "Problem" }[worst] : "—");
}

function renderDash() {
  if (app.tab !== "dash") return;
  renderLink();
  renderCar();
  renderSensors();
  renderPi();
}

// ---------- GPS, motion sensor, clock (status.sensors, carpi_sensors.py) ----------
// Only their state: the position is never sent to the phone (it stays in the Pi's private track).

const CLOCK_SOURCE = { ntp: "Synced from the internet", gps: "Set from the GPS", phone: "Set from this phone",
  rtc: "From the clock chip (PiRTC)", none: "Not synced: times may be off" };
const IMU_STATE = { aligned: "Aligned to the car",
  aligning: "Aligning: stop for a few seconds, then speed up and brake in a straight line", none: "Not found" };

function renderSensors() {
  const s = connected() ? (app.status || {}).sensors : null;
  $("#sensors-card").hidden = !s;                  // an older logger doesn't report them
  if (!s) return;
  const g = s.gps || {}, m = s.imu || {};
  const gps = g.state === "fix" ? `Fix · ${num(g.sats) ? g.sats : "?"} satellites${num(g.hdop) ? ` · HDOP ${g.hdop.toFixed(1)}` : ""}`
    : g.state === "searching" ? `Searching for satellites${num(g.sats) ? ` (${g.sats} seen)` : ""}` : "Not found";
  const found = [g.state, m.state].filter((x) => x && x !== "none");
  const ready = found.length && (g.state === "fix" || g.state === "none" || !g.state) && (m.state === "aligned" || m.state === "none" || !m.state);
  chip($("#sensors-chip"), !found.length ? "" : ready ? "ok" : "warn", !found.length ? "None fitted" : ready ? "Ready" : "Starting");
  $("#sensors-kv").innerHTML = [["GPS", gps], ["Motion sensor", IMU_STATE[m.state] || "—"], ["Clock", CLOCK_SOURCE[s.clock] || "—"]]
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
}

// ---------- live ----------
// The Live tab asks for the logger's latest readings ("live", carpi_control.py) twice a second
// while it's on screen. It only shows values the active preset collects: it never changes logging.

const LIVE_EVERY_MS = 500;
const LIVE_STALE_S = 5;          // a reading older than this is greyed out
const TREND_S = 60;
const DEFAULT_TILES = ["rpm", "speed_kph", "boost", "coolant_c"];
// Warm-up stages in °C. Oil when the logger reads it; otherwise coolant stands in, with higher
// thresholds because coolant warms faster than oil. General guidance, not Audi's numbers.
const WARMUP = { oil: { warming: 60, warm: 80 }, coolant: { warming: 70, warm: 90 } };
const STAGES = {
  cold: ["Cold", "Drive gently: under ~3,000 rpm, light throttle, no hard boost."],
  warming: ["Warming up", "Normal driving is fine. Save full throttle for later."],
  warm: ["Warm: full power OK", ""],
};
const ETA_MIN_RISE = 0.3 / 60;   // °C per second: slower than this, don't guess an ETA

// How each logger column shows on a tile. null = not shown on its own (feeds a derived value, or
// isn't useful live). "temp" and "speed" follow the unit toggles. Columns not listed (new catalog
// values) use the catalog's label and unit.
const SHOW = {
  rpm: { label: "Engine speed", unit: "rpm", d: 0 },
  speed_kph: { label: "Speed", kind: "speed", d: 0 },
  map_kpa: { label: "Manifold pressure", unit: "kPa", d: 0 },
  load_pct: { label: "Load", unit: "%", d: 0 },
  abs_load_pct: { label: "Absolute load", unit: "%", d: 0 },
  timing_deg: { label: "Timing", unit: "°", d: 1 },
  stft_pct: { label: "Short-term trim", unit: "%", d: 1 },
  ltft_pct: { label: "Long-term trim", unit: "%", d: 1 },
  lambda: { label: "Lambda", unit: "", d: 3 },
  lambda_cmd: { label: "Commanded lambda", unit: "", d: 3 },
  rail_kpa: { label: "Fuel rail", unit: "bar", d: 0, scale: 0.01 },
  pedal_pct: { label: "Pedal", unit: "%", d: 0 },
  throttle_pct: { label: "Throttle", unit: "%", d: 0 },
  coolant_c: { label: "Coolant", kind: "temp", d: 0 },
  oil_c: { label: "Oil", kind: "temp", d: 0 },
  iat_c: { label: "Intake air", kind: "temp", d: 0 },
  ambient_c: { label: "Ambient", kind: "temp", d: 0 },
  cat_temp_c: { label: "Catalyst", kind: "temp", d: 0 },
  volts: { label: "Voltage", unit: "V", d: 1 },
  baro_kpa: { label: "Barometric", unit: "kPa", d: 0 },
  fuel_pct: { label: "Fuel level", unit: "%", d: 0 },
  o2s2_v: { label: "Rear O2", unit: "V", d: 2 },
  lt_o2s2_trim_pct: { label: "Rear O2 trim", unit: "%", d: 1 },
  run_time_s: { label: "Run time", kind: "duration" },
  purge_pct: { label: "EVAP purge", unit: "%", d: 0 },
  fuel_status: { label: "Fuel system", kind: "fuelsys" },
  boost_act_kpa: null, boost_cmd_kpa: null, o2s1_ma: null, o2s2_trim_pct: null,
  // GPS and motion sensor (carpi_sensors.py; offered when the Pi reports them)
  gps_speed_kph: { label: "GPS speed", kind: "speed", d: 0 },
  gps_alt_m: { label: "Altitude", kind: "alt", d: 0 },
  gps_heading_deg: { label: "Heading", unit: "°", d: 0 },
  gps_sats: { label: "Satellites", unit: "", d: 0 },
  accel_fwd_g: { label: "Forward g", unit: "g", d: 2 },
  accel_side_g: { label: "Sideways g (left +)", unit: "g", d: 2 },
  accel_peak_g: { label: "Peak g", unit: "g", d: 2 },
  yaw_dps: { label: "Turning rate (left +)", unit: "°/s", d: 0 },
  gps_hdop: null, accel_up_g: null, imu_x_g: null, imu_y_g: null, imu_z_g: null, imu_gx_dps: null, imu_gy_dps: null,
  imu_gz_dps: null,
};
const SENSOR_COLUMNS = ["gps_speed_kph", "gps_alt_m", "gps_heading_deg", "gps_sats", "gps_hdop", "accel_fwd_g",
  "accel_side_g", "accel_up_g", "accel_peak_g", "yaw_dps"];
const SENSOR_TILES = { gps: ["gps_speed_kph", "gps_alt_m", "gps_heading_deg", "gps_sats"],
  imu: ["gmeter", "accel_fwd_g", "accel_side_g", "accel_peak_g", "yaw_dps"] };
const GMETER_TRAIL_S = 5;
// Values worked out from two columns. They appear right after the "after" column.
const DERIVED = {
  boost: { label: "Boost", unit: "psi", d: 1, from: ["boost_act_kpa", "baro_kpa"], after: "boost_act_kpa",
    calc: (v) => (v.boost_act_kpa - v.baro_kpa) / 6.895 },
  trim: { label: "Total fuel trim", unit: "%", d: 1, from: ["stft_pct", "ltft_pct"], after: "ltft_pct",
    calc: (v) => v.stft_pct + v.ltft_pct },
  gmeter: { label: "G-meter", unit: "g", d: 2, kind: "gmeter", from: ["accel_fwd_g", "accel_side_g"], after: null,
    calc: (v) => Math.hypot(v.accel_fwd_g, v.accel_side_g) },
};

const liveSupported = () => num(app.protocol) && app.protocol >= 2;

// Logger columns the active preset is collecting on this car.
function collectedColumns() {
  const s = app.status || {};
  const id = s.state === "logging" && s.preset ? s.preset.id : app.active;
  const preset = app.presets.find((p) => p.id === id);
  if (!preset) return [];
  return app.catalog
    .filter((c) => preset.weights[c.id] > 0 && (!app.supported || app.supported.includes(c.id)))
    .flatMap((c) => c.columns);
}

// What the picker offers: shown columns plus derived values whose inputs are collected.
function liveChoices() {
  const cols = collectedColumns();
  const have = new Set(cols);
  const out = [];
  for (const col of cols) {
    if (SHOW[col] !== null) out.push(col);
    for (const [id, d] of Object.entries(DERIVED)) {
      if (d.after === col && d.from.every((c) => have.has(c))) out.push(id);
    }
  }
  const sensors = (app.status || {}).sensors || {};
  if (sensors.gps && sensors.gps.state && sensors.gps.state !== "none") out.push(...SENSOR_TILES.gps);
  if (sensors.imu && sensors.imu.state === "aligned") out.push(...SENSOR_TILES.imu);
  return out;
}

function liveInfo(id) {
  if (DERIVED[id]) return DERIVED[id];
  if (SHOW[id]) return SHOW[id];
  const c = app.catalog.find((x) => x.columns.includes(id));
  return { label: c ? c.label : id, unit: c ? c.unit : "", d: 1 };
}

// {v, age} for a column or derived value from the last reply, ages brought up to now.
function liveValue(id) {
  if (!connected() || !app.live || !app.live.values) return null;
  const since = (performance.now() - app.live.at) / 1000;
  const get = (col) => {
    const x = app.live.values[col];
    return Array.isArray(x) && num(x[0]) ? { v: x[0], age: x[1] + since } : null;
  };
  const d = DERIVED[id];
  if (!d) return get(id);
  const parts = d.from.map(get);
  if (parts.some((p) => !p)) return null;
  return { v: d.calc(Object.fromEntries(d.from.map((c, i) => [c, parts[i].v]))), age: Math.max(...parts.map((p) => p.age)) };
}

const toF = (c) => c * 9 / 5 + 32;
const tempUnit = () => (app.units.temp === "F" ? "°F" : "°C");
const showTemp = (c) => (app.units.temp === "F" ? toF(c) : c);

// A value in the units it's shown in (numbers only; durations stay in seconds).
function liveConvert(id, v) {
  const info = liveInfo(id);
  if (info.kind === "temp") return showTemp(v);
  if (info.kind === "speed") return app.units.speed === "mph" ? v * 0.621371 : v;
  if (info.kind === "alt") return app.units.speed === "mph" ? v * 3.28084 : v;
  return info.scale ? v * info.scale : v;
}

// PID 03, fuel system status (carpi_logger.FUEL_STATUS)
const FUEL_SYSTEM = { 1: "open loop, cold", 2: "closed loop", 4: "open loop, load", 8: "open loop, fault",
  16: "closed loop, fault" };

function liveFormat(id, v) {
  const info = liveInfo(id);
  if (info.kind === "duration") return { text: fmtDuration(v), unit: "" };
  if (info.kind === "fuelsys") return { text: FUEL_SYSTEM[v] || String(v), unit: "" };
  const mph = app.units.speed === "mph";
  const unit = info.kind === "temp" ? tempUnit() : info.kind === "speed" ? (mph ? "mph" : "km/h")
    : info.kind === "alt" ? (mph ? "ft" : "m") : info.unit;
  return { text: liveConvert(id, v).toFixed(info.d ?? 1), unit };
}

// Columns to ask for: what the tiles and the warm-up card need. Missing ones are just absent.
function liveCols() {
  const cols = new Set(["coolant_c", "oil_c", "run_time_s"]);
  for (const id of selectedTiles()) (DERIVED[id] ? DERIVED[id].from : [id]).forEach((c) => cols.add(c));
  return [...cols];
}

function selectedTiles() {
  const chosen = app.liveSel || DEFAULT_TILES;
  return liveChoices().filter((id) => chosen.includes(id));
}

function startLive() {
  stopLive();
  let inFlight = false;
  app.liveTimer = setInterval(async () => {
    if (app.tab !== "live" || document.hidden || !connected() || app.editing || inFlight) return;
    if (!app.catalog.length || !liveSupported()) return;
    inFlight = true;                     // a slow reply must not stack up requests behind it
    try {
      const msg = await app.link.request("live", { cols: liveCols() });
      onLive(msg.live || {});
    } catch (e) {
      if (/unknown command/i.test(e.message)) { app.protocol = 1; renderLive(); }   // an older Pi
    } finally { inFlight = false; }
  }, LIVE_EVERY_MS);
}

function stopLive() { clearInterval(app.liveTimer); app.liveTimer = null; }

function onLive(live) {
  app.live = { state: live.state, values: live.values || {}, at: performance.now() };
  const now = performance.now() / 1000;
  for (const id of selectedTiles()) {
    const x = liveValue(id);
    const h = app.liveHist[id] || (app.liveHist[id] = []);
    if (x && x.age <= LIVE_STALE_S) h.push([now, x.v]);
    while (h.length && h[0][0] < now - TREND_S) h.shift();
  }
  const f = liveValue("accel_fwd_g"), sd = liveValue("accel_side_g");
  if (f && sd && f.age <= LIVE_STALE_S && sd.age <= LIVE_STALE_S) {
    app.gHist.push([now, f.v, sd.v]);
    app.gPeak = Math.max(app.gPeak, Math.hypot(f.v, sd.v));
  }
  while (app.gHist.length && app.gHist[0][0] < now - GMETER_TRAIL_S) app.gHist.shift();
  renderLive();
}

// ---- rendering ----

function liveHint() {
  if (!connected()) return "Connect to CarPi to see live values.";
  if (app.protocol !== null && !liveSupported()) {
    return "The CarPi software on this Pi is older than this page and doesn't send live values yet. "
      + "In an SSH session on the Pi: cd ~/carpi && git pull, then sudo systemctl restart carpi-logger carpi-ble";
  }
  if (app.live && app.live.state !== "logging") {
    const s = app.status || {};
    return `Not reading the car right now (${(STATES[s.state] || STATES.unknown).toLowerCase()}). `
      + "Values appear once the logger is reading the engine: turn the ignition on.";
  }
  return "";
}

function renderLive() {
  if (app.tab !== "live") return;
  const hint = liveHint();
  $("#live-hint").textContent = hint;
  $("#live-hint").hidden = !hint;
  $("#u-temp").textContent = tempUnit();
  $("#u-speed").textContent = app.units.speed === "mph" ? "mph" : "km/h";
  renderChips();
  updateTiles();
  renderWarmup();
}

function renderChips() {
  const choices = liveChoices();
  const chosen = app.liveSel || DEFAULT_TILES;
  const key = `${choices.join(",")}|${chosen.join(",")}`;
  if (key === app.liveChipKey) return;            // rebuilding mid-tap would eat the tap
  app.liveChipKey = key;
  $("#live-chips").innerHTML = choices.length
    ? choices.map((id) => `<button class="vchip" type="button" data-id="${esc(id)}" aria-pressed="${chosen.includes(id)}">${esc(liveInfo(id).label)}</button>`).join("")
    : `<span class="sub">${connected() && app.presets.length ? "The active preset isn't collecting anything this page can show." : "Values appear here once connected."}</span>`;
  buildTiles();
}

function buildTiles() {
  $("#live-tiles").innerHTML = selectedTiles().map((id) => {
    const open = app.liveOpen.has(id);
    if (id === "gmeter") return gmeterTile();
    return `<button class="ltile${open ? " open" : ""}" type="button" data-id="${esc(id)}" aria-expanded="${open}">
      <span class="k"><span>${esc(liveInfo(id).label)}</span><span class="age"></span></span>
      <span class="v"><span class="num">—</span><small class="u"></small></span>
      <span class="trend"><svg viewBox="0 0 300 70" preserveAspectRatio="none" aria-hidden="true"><polyline points=""/></svg>
        <span class="mm"><span>last ${TREND_S} s</span><span class="mmv"></span></span></span>
    </button>`;
  }).join("");
  updateTiles();
}

function updateTiles() {
  for (const el of document.querySelectorAll("#live-tiles .ltile")) {
    const id = el.dataset.id;
    const x = liveValue(id);
    const numEl = el.querySelector(".num"), unitEl = el.querySelector(".u"), ageEl = el.querySelector(".age");
    if (!x) {
      numEl.textContent = "—";
      unitEl.textContent = "";
      ageEl.textContent = "";
      el.classList.add("stale");
    } else {
      const f = liveFormat(id, x.v);
      numEl.textContent = f.text;
      unitEl.textContent = f.unit;
      ageEl.textContent = x.age < 9.5 ? `${x.age.toFixed(1)} s` : ago(x.age);
      el.classList.toggle("stale", x.age > LIVE_STALE_S);
    }
    if (id === "gmeter") drawGmeter(el);
    else if (el.classList.contains("open")) drawTrend(el, id);
  }
}

// The g-meter: forward g up (braking down), turning left to the left, the last 5 s as a trail and
// the highest g since the page opened as a ring. Rings at 0.5 g and 1 g.
function gmeterTile() {
  return `<div class="ltile gmeter" data-id="gmeter">
    <span class="k"><span>${esc(DERIVED.gmeter.label)}</span><span class="age"></span></span>
    <span class="v"><span class="num">—</span><small class="u"></small></span>
    <svg viewBox="-1.15 -1.15 2.3 2.3" role="img" aria-label="G-meter: forward up, braking down, left turns left">
      <circle r="1" class="ring"/><circle r="0.5" class="ring"/>
      <line x1="-1.1" y1="0" x2="1.1" y2="0" class="axis"/><line x1="0" y1="-1.1" x2="0" y2="1.1" class="axis"/>
      <text x="0" y="-1.02" class="lbl">go</text><text x="0" y="1.1" class="lbl">brake</text>
      <circle r="0" class="peak"/><polyline points="" class="trail"/><circle r="0.07" cx="0" cy="0" class="dot"/>
    </svg>
    <span class="mm"><span>peak <span class="pk">—</span></span><span>last ${GMETER_TRAIL_S} s</span></span>
  </div>`;
}

function drawGmeter(el) {
  const clamp = (x) => Math.max(-1.1, Math.min(1.1, x));
  const xy = ([, f, s]) => [clamp(-s), clamp(-f)];        // left is -x; forward is up (-y in SVG)
  const h = app.gHist;
  el.querySelector(".trail").setAttribute("points", h.map((p) => xy(p).map((v) => v.toFixed(3)).join(",")).join(" "));
  const dot = el.querySelector(".dot"), last = h[h.length - 1];
  const [x, y] = last ? xy(last) : [0, 0];
  dot.setAttribute("cx", x.toFixed(3));
  dot.setAttribute("cy", y.toFixed(3));
  el.querySelector(".peak").setAttribute("r", Math.min(app.gPeak, 1.1).toFixed(3));
  el.querySelector(".pk").textContent = app.gPeak > 0 ? `${app.gPeak.toFixed(2)} g` : "—";
}

function drawTrend(el, id) {
  const h = app.liveHist[id] || [];
  const line = el.querySelector("polyline"), mm = el.querySelector(".mmv");
  if (h.length < 2) { line.setAttribute("points", ""); mm.textContent = "collecting…"; return; }
  const now = performance.now() / 1000;
  const ys = h.map(([, v]) => liveConvert(id, v));
  const lo = Math.min(...ys), hi = Math.max(...ys), span = hi - lo || 1;
  line.setAttribute("points", h.map(([t], i) =>
    `${((t - (now - TREND_S)) / TREND_S * 300).toFixed(1)},${(66 - (ys[i] - lo) / span * 62).toFixed(1)}`).join(" "));
  const d = liveInfo(id).kind === "duration" ? 0 : liveInfo(id).d ?? 1;
  mm.textContent = `min ${lo.toFixed(d)} · max ${hi.toFixed(d)}`;
}

// Least-squares slope (°C/s) over the last minute of the warm-up reference, or null.
function warmSlope() {
  const now = performance.now() / 1000;
  const pts = app.warmHist.filter(([t]) => t >= now - 60);
  if (pts.length < 5 || pts[pts.length - 1][0] - pts[0][0] < 20) return null;
  const mt = pts.reduce((a, [t]) => a + t, 0) / pts.length;
  const mv = pts.reduce((a, [, v]) => a + v, 0) / pts.length;
  const num_ = pts.reduce((a, [t, v]) => a + (t - mt) * (v - mv), 0);
  const den = pts.reduce((a, [t]) => a + (t - mt) ** 2, 0);
  return den ? num_ / den : null;
}

function renderWarmup() {
  const card = $("#warmup");
  const reading = connected() && app.live && app.live.state === "logging";
  const oil = reading ? liveValue("oil_c") : null;
  const cool = reading ? liveValue("coolant_c") : null;
  const basis = oil ? "oil" : cool ? "coolant" : null;
  const ref = basis === "oil" ? oil.v : cool ? cool.v : null;
  const th = WARMUP[basis || "oil"];
  const deg = (c) => `${showTemp(c).toFixed(0)}<small>${tempUnit()}</small>`;
  const oilInCatalog = app.catalog.some((c) => c.columns.includes("oil_c"));

  // warm-up history for the ETA: one point per new reply, at most one a second (reset when the
  // basis changes). Redraws without a new reply add nothing.
  if (reading && basis && app.live.at !== app.warmAt) {
    app.warmAt = app.live.at;
    const t = app.live.at / 1000;
    if (app.warmBasis !== basis) { app.warmHist = []; app.warmBasis = basis; }
    const last = app.warmHist[app.warmHist.length - 1];
    if (!last || t - last[0] >= 1) app.warmHist.push([t, ref]);
    while (app.warmHist.length && app.warmHist[0][0] < t - 90) app.warmHist.shift();
  }

  let stage = null, label = "Waiting for the engine", advice = "Readings appear once the logger is reading the car.";
  if (reading && !basis) {
    label = "No temperature to go on";
    advice = "Add coolant temperature to the active preset (Logging tab) to use the warm-up card.";
  } else if (reading) {
    stage = ref >= th.warm ? "warm" : ref >= th.warming ? "warming" : "cold";
    [label, advice] = STAGES[stage];
  }
  const st = $("#w-stage");
  st.className = `stage${stage ? " " + stage : ""}`;
  st.textContent = label;
  $("#w-advice").textContent = advice;

  $("#w-oil").innerHTML = oil ? deg(oil.v) : `—<small>&nbsp;${oilInCatalog ? "not collected" : "not set up"}</small>`;
  $("#w-cool").innerHTML = cool ? deg(cool.v) : "—";

  const slope = stage && stage !== "warm" ? warmSlope() : null;
  let eta = "—";
  if (stage === "warm") eta = "now";
  else if (slope !== null && slope >= ETA_MIN_RISE) {
    const min = (th.warm - ref) / slope / 60;
    if (min <= 30) eta = `~${Math.max(1, Math.ceil(min))}<small>min</small>`;
  }
  $("#w-eta").innerHTML = eta;

  $("#w-bar").style.width = `${ref === null ? 0 : Math.min(100, Math.max(3, ref / th.warm * 100))}%`;
  $("#w-m1").textContent = `${showTemp(th.warming).toFixed(0)}°`;
  $("#w-m2").textContent = `${showTemp(th.warm).toFixed(0)}° ${basis || "oil"}`;
  const standin = $("#w-standin");
  standin.hidden = !(reading && basis === "coolant");
  standin.textContent = `${oilInCatalog ? "Oil temperature isn't in the active preset" : "Oil temperature isn't set up yet"}, `
    + `so this uses coolant as a stand-in and asks for ${showTemp(WARMUP.coolant.warm).toFixed(0)} ${tempUnit()} `
    + `instead of ${showTemp(WARMUP.oil.warm).toFixed(0)} ${tempUnit()}, because oil warms more slowly than coolant.`;

  // since start: the engine's own run timer when collected, else the drive's elapsed time
  const run = reading ? liveValue("run_time_s") : null;
  const since = run ? run.v + Math.min(run.age, LIVE_STALE_S) : reading && num((app.status || {}).elapsed_s) ? app.status.elapsed_s : null;
  chip($("#w-chip"), "", since === null ? "—" : `${fmtDuration(since)} since start`);

  const temp = basis ? `${showTemp(ref).toFixed(0)} ${tempUnit()} ${basis}` : "";
  const etaText = eta.startsWith("~") ? eta.replace(/<small>min<\/small>/, " min") : "";
  $("#w-summary").textContent = [label, temp, etaText].filter(Boolean).join(" · ");

  const choice = store("carpi.warmup");             // "open" | "closed" | null (automatic)
  const collapsed = choice ? choice === "closed" : stage === "warm";
  card.classList.toggle("collapsed", collapsed);
  $("#w-toggle").setAttribute("aria-expanded", String(!collapsed));
}

$("#w-toggle").addEventListener("click", () => {
  store("carpi.warmup", $("#warmup").classList.contains("collapsed") ? "open" : "closed");
  renderWarmup();
});

$("#live-chips").addEventListener("click", (e) => {
  const b = e.target.closest(".vchip");
  if (!b) return;
  const chosen = new Set(app.liveSel || DEFAULT_TILES);
  if (chosen.has(b.dataset.id)) chosen.delete(b.dataset.id); else chosen.add(b.dataset.id);
  app.liveSel = [...chosen];
  store("carpi.live", app.liveSel);
  renderChips();
});

$("#live-tiles").addEventListener("click", (e) => {
  const el = e.target.closest(".ltile");
  if (!el) return;
  const id = el.dataset.id;
  if (app.liveOpen.has(id)) app.liveOpen.delete(id); else app.liveOpen.add(id);
  el.classList.toggle("open", app.liveOpen.has(id));
  el.setAttribute("aria-expanded", String(app.liveOpen.has(id)));
  updateTiles();
});

$("#u-temp").addEventListener("click", () => {
  app.units.temp = app.units.temp === "F" ? "C" : "F";
  store("carpi.units", app.units);
  renderLive();
});

$("#u-speed").addEventListener("click", () => {
  app.units.speed = app.units.speed === "mph" ? "kph" : "mph";
  store("carpi.units", app.units);
  renderLive();
});

// ---------- settings ----------
// Wi-Fi, power and clock on the Pi (protocol 3: carpi_net.py / carpi_admin.py, allowed by
// pi-setup/50-carpi.rules); protocol 4 adds the time zone, matched to the phone's on connect.
// A Wi-Fi password only ever lives in the form field: it's cleared the moment it's sent with
// net_add, and never kept in app state or localStorage.

const NET_EVERY_MS = 5000;
const NET_FAST_MS = 2000;          // for 20 s after a connect, to show the result
const SETUP_RE = /not available on this Pi|isn't set up for settings/i;
const settingsSupported = () => num(app.protocol) && app.protocol >= 3;
let netLast = -Infinity;
let netInFlight = false;

async function netRequest(cmd, args = {}, quiet = false) {
  try {
    const msg = await app.link.request(cmd, args);
    app.netErr = null;
    if (msg.wifi) app.net = msg;
    renderSettings();
    return msg;
  } catch (e) {
    if (SETUP_RE.test(e.message)) app.netErr = e.message;
    else if (!quiet) toast(e.message, true);
    renderSettings();
    return null;
  }
}

function settingsHint() {
  if (!connected()) return "Connect to CarPi to change its settings.";
  if (app.protocol !== null && !settingsSupported()) {
    return "The CarPi software on this Pi doesn't have settings yet. In an SSH session on the Pi: "
      + "cd ~/carpi && git pull, then sudo ~/carpi/pi-setup/install.sh";
  }
  return app.netErr || "";
}

function renderSettings() {
  if (app.tab !== "settings") return;
  const hint = settingsHint();
  $("#settings-hint").textContent = hint;
  $("#settings-hint").hidden = !hint;
  const on = connected() && settingsSupported() && !app.netErr;
  for (const id of ["#net-add-open", "#ssh-copy", "#clock-sync", "#pi-restart", "#pi-shutdown"]) $(id).disabled = !on;
  if (!on) $("#addnet").hidden = true;
  renderWifi(on);
  renderPiInfo(on);
  renderUploads();
  renderBeeps();
}

function renderWifi(on) {
  const n = on ? app.net : null;
  if (!n) {
    chip($("#wifi-chip"), "", "—");
    $("#wifi-line").textContent = on ? "Reading the Pi's Wi-Fi…" : "—";
    $("#wifi-sub").textContent = "";
    $("#nets").innerHTML = "";
    return;
  }
  const w = n.wifi || {};
  const up = w.state === "connected";
  chip($("#wifi-chip"), up ? "ok" : "warn", up ? "Connected" : "Offline", up);
  $("#wifi-line").textContent = up ? `Connected to ${w.ssid || "Wi-Fi"}`
    : /^connecting/.test(w.state || "") ? "Connecting…" : "Not connected to Wi-Fi";
  $("#wifi-sub").textContent = [num(w.signal) ? `signal ${w.signal}%` : null, w.ip].filter(Boolean).join(" · ");
  const saved = n.saved || [];
  $("#nets").innerHTML = saved.length ? saved.map((x, i) => `
    <li class="net${x.active ? " active" : ""}" data-uuid="${esc(x.uuid)}">
      <span><span class="name">${esc(x.ssid)}</span>${x.active ? ` <span class="badge active">Connected</span>` : ""}
        <br><span class="meta">${i === 0 ? "tried first" : `tried #${i + 1}`}</span></span>
      <span class="net-actions">
        <button class="btn arrow" type="button" data-act="up" aria-label="Move ${esc(x.ssid)} up" ${i === 0 ? "disabled" : ""}>↑</button>
        <button class="btn arrow" type="button" data-act="down" aria-label="Move ${esc(x.ssid)} down" ${i === saved.length - 1 ? "disabled" : ""}>↓</button>
        ${x.active ? "" : `<button class="btn" type="button" data-act="connect">Connect</button>`}
        <button class="btn danger" type="button" data-act="forget">Forget</button>
      </span>
    </li>`).join("") : `<li class="sub">No saved networks: the Pi won't join any Wi-Fi. Add one below.</li>`;
}

function renderPiInfo(on) {
  const n = on ? app.net || {} : {};
  const c = on ? app.clock : null;
  const clockText = !c ? "—" : c.synced ? CLOCK_SOURCE.ntp : CLOCK_SOURCE[c.source] || CLOCK_SOURCE.none;
  const trusted = c && (c.synced || ["gps", "phone", "rtc"].includes(c.source));
  const short = { gps: "Clock from GPS", phone: "Clock from phone", rtc: "Clock from RTC" };
  chip($("#clock-chip"), !c ? "" : trusted ? "ok" : "warn",
    !c ? "—" : c.synced ? "Clock synced" : short[c.source] || "Clock not synced");
  const other = Object.entries(n.addresses || {}).filter(([iface]) => iface !== "wlan0")
    .map(([iface, ips]) => `${iface} ${ips.join(", ")}`);
  const rows = [["Hostname", n.hostname || "—"], ["Wi-Fi address", (n.wifi && n.wifi.ip) || "—"]];
  if (other.length) rows.push(["Other", other.join(" · ")]);
  if (c && "zone" in c) {                        // protocol 4
    const pz = phoneZone();
    rows.push(["Time zone", !c.zone ? "—" : c.zone === pz ? `${c.zone} · matches this phone`
      : `${c.zone} · this phone: ${pz || "unknown"}`]);
  }
  rows.push(["Clock", clockText]);
  $("#pi-kv").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  $("#ssh-copy").disabled = !on || !sshTarget();
  $("#clock-sync").disabled = !on || !!(c && c.synced);
}

// carpi_sync.Uploads.status() -> [chip kind, chip text, line]
function syncSummary(s) {
  if (!("set_up" in s)) return ["warn", "Unknown", `Couldn't read the upload status: ${s.error || "unknown error"}`];
  if (!s.set_up) return ["", "Not set up", "Not set up on this Pi yet"];
  if (s.state === "uploading") return ["", "Uploading", "Uploading…"];
  const join = (...parts) => parts.filter(Boolean).join(" · ");
  const n = s.waiting || 0;
  const drives = n ? `${n} drive${n === 1 ? "" : "s"} to upload` : "";
  const next = !num(s.next_try_s) ? "" : s.next_try_s < 30 ? "next try soon"
    : `next try in about ${Math.round(s.next_try_s / 60) || 1} min`;
  if (s.state === "failed") return ["crit", "Failed", join(`Failed: ${s.error || "unknown error"}`, next)];
  if (!s.auto) {
    return ["", "Off", join("Automatic uploads off", drives,
      num(s.last_success_age_s) ? `backed up ${ago(s.last_success_age_s)}` : "")];
  }
  if (s.state === "waiting") return ["warn", "Waiting", join("Waiting for internet", drives, next)];
  if (s.state === "ok") {
    return ["ok", "Backed up", join(num(s.last_success_age_s) ? `Backed up ${ago(s.last_success_age_s)}` : "Backed up",
      drives || "nothing waiting")];
  }
  return ["", "Pending", join("Nothing uploaded since the Pi started", next)];
}

// The switches work before uploads are set up (the logger reads the publish setting either way);
// Upload now needs the setup.
function renderUploads() {
  const s = app.sync, card = $("#uploads-card");
  card.hidden = !s;
  if (!s) return;
  const on = connected() && num(app.protocol) && app.protocol >= 5;
  card.classList.toggle("is-off", !on);
  const [kind, label, line] = on ? syncSummary(s) : ["", "—", "—"];
  chip($("#sync-chip"), kind, label, kind === "ok");
  $("#sync-line").textContent = line;
  if (!app.syncBusy) {
    $("#up-auto").checked = s.auto !== false;
    $("#up-publish").checked = s.publish !== false;
  }
  $("#up-auto").disabled = $("#up-publish").disabled = !on || app.syncBusy;
  $("#up-now").disabled = !on || app.syncBusy || !s.set_up || s.state === "uploading";
}

// ---- beeps (protocol 8, carpi_beep.py): the optional Modulino Buzzer ----
const BUZZER = {
  found: ["ok", "Buzzer found", ""],
  "not found": ["warn", "No buzzer", "Nothing answers on the motion sensor's I2C bus at 0x1E: check the buzzer's cable."],
  unknown: ["", "Not tried yet", "The Pi tries the buzzer the first time something beeps; Test beeps tries it now."],
};

function renderBeeps() {
  const b = app.beep, card = $("#beeps-card");
  card.hidden = !b;
  if (!b) return;
  const on = connected() && num(app.protocol) && app.protocol >= 8;
  card.classList.toggle("is-off", !on);
  const [kind, label, hint] = on ? BUZZER[b.buzzer] || BUZZER.unknown : ["", "—", ""];
  chip($("#beep-chip"), kind, label, kind === "ok");
  $("#beep-hint").textContent = hint;
  $("#beep-hint").hidden = !hint;
  if (!app.beepBusy) $("#beep-on").checked = b.on !== false;
  $("#beep-on").disabled = $("#beep-test").disabled = !on || app.beepBusy;
}

async function beepRequest(cmd, args) {
  app.beepBusy = true;
  renderSettings();
  try {
    const r = await app.link.request(cmd, args);
    app.beep = r.beep;
    return r;
  } catch (e) {
    toast(e.message, true);
    return null;
  } finally {
    app.beepBusy = false;
    renderSettings();                              // also puts a refused switch back
  }
}

$("#beep-on").addEventListener("change", async (e) => {
  const on = e.target.checked;
  if (await beepRequest("beep", { on })) toast(on ? "Beeps on" : "Beeps off: the Pi stays quiet, problems too");
});

$("#beep-test").addEventListener("click", async () => {
  if (await beepRequest("beep_test")) toast("Playing all four: ready, recording, sensors ready, problem");
});

function sshTarget() {
  const n = app.net || {};
  const ip = (n.wifi && n.wifi.ip) || Object.values(n.addresses || {}).flat()[0];
  return ip ? `ssh carpi@${ip}` : null;
}

// ---- saved networks: reorder, connect, forget ----
$("#nets").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-act]");
  const li = e.target.closest(".net");
  if (!btn || !li || !app.net) return;
  const saved = app.net.saved || [];
  const i = saved.findIndex((x) => x.uuid === li.dataset.uuid);
  if (i < 0) return;
  const net = saved[i];
  switch (btn.dataset.act) {
    case "up": case "down": {
      const j = btn.dataset.act === "up" ? i - 1 : i + 1;
      const order = saved.map((x) => x.uuid);
      [order[i], order[j]] = [order[j], order[i]];
      await netRequest("net_priority", { order });
      break;
    }
    case "connect":
      if (await netRequest("net_connect", { uuid: net.uuid })) {
        toast(`Connecting to ${net.ssid}…`);
        app.netFastUntil = performance.now() + 20000;
      }
      break;
    case "forget": {
      const last = saved.length === 1;
      const text = `Forget "${net.ssid}"? The Pi won't join it again until you add it back.`
        + (last ? " It's the only saved network: the Pi will have no Wi-Fi (Bluetooth still works)." : "")
        + (net.active ? " The Pi disconnects from it now, which ends any SSH session over it." : "");
      if (await confirmBox(text, "Forget") && await netRequest("net_forget", { uuid: net.uuid })) toast(`Forgot "${net.ssid}"`);
      break;
    }
  }
});

// ---- adding a network ----
async function scanNearby(rescan) {
  const msg = await netRequest("net_scan", { rescan });
  if (!msg) return;
  app.nearby = msg.nearby || [];
  $("#nearby").innerHTML = app.nearby.length ? app.nearby.map((x) => `
    <li><button type="button" data-ssid="${esc(x.ssid)}" data-secured="${x.secured}">
      <span>${x.secured ? "🔒 " : ""}${esc(x.ssid)}${x.saved ? ` <span class="badge">saved</span>` : ""}</span>
      <span class="sig">${x.signal}%</span>
    </button></li>`).join("") : `<li class="sub">No networks found yet.</li>`;
}

async function openAdd() {
  $("#addnet").hidden = false;
  $("#net-form").hidden = true;
  $("#nearby").innerHTML = `<li class="sub">Scanning…</li>`;
  await scanNearby(true);
  setTimeout(() => { if (!$("#addnet").hidden) scanNearby(false); }, 4000);   // results trickle in
}

function closeAdd() {
  $("#net-pass").value = "";
  $("#net-err").hidden = true;
  $("#net-form").hidden = true;
  $("#addnet").hidden = true;
}

function openForm(ssid, secured) {
  $("#net-form").hidden = false;
  $("#net-ssid").value = ssid;
  $("#net-pass").value = "";
  $("#net-pass").placeholder = secured ? "" : "open network: leave empty";
  $("#net-err").hidden = true;
  (ssid ? $("#net-pass") : $("#net-ssid")).focus();
}

function formError(text) {
  $("#net-err").textContent = text;
  $("#net-err").hidden = false;
}

$("#net-add-open").addEventListener("click", openAdd);
$("#net-rescan").addEventListener("click", () => scanNearby(true));
$("#net-cancel").addEventListener("click", closeAdd);
$("#net-other").addEventListener("click", () => openForm("", true));
$("#nearby").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-ssid]");
  if (b) openForm(b.dataset.ssid, b.dataset.secured === "true");
});
$("#net-show").addEventListener("click", (e) => {
  const show = $("#net-pass").type === "password";
  $("#net-pass").type = show ? "text" : "password";
  e.target.textContent = show ? "Hide" : "Show";
  e.target.setAttribute("aria-pressed", String(show));
});

$("#net-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const ssid = $("#net-ssid").value;
  const connect = !!(e.submitter && e.submitter.value === "connect");
  const bytes = new TextEncoder().encode(ssid).length;
  const pw = $("#net-pass").value;
  if (bytes < 1 || bytes > 32) { formError("Network name: 1 to 32 characters."); return; }
  if (pw && (pw.length < 8 || pw.length > 63)) { formError("Password: 8 to 63 characters, or empty for an open network."); return; }
  $("#net-pass").value = "";                     // sent once, never kept
  try {
    const msg = await app.link.request("net_add", { ssid, password: pw, connect });
    app.net = msg;
    closeAdd();
    toast(connect ? `Saved "${ssid}", connecting…` : `Saved "${ssid}"`);
    if (connect) app.netFastUntil = performance.now() + 20000;
    renderSettings();
  } catch (err) {
    formError(`${err.message} Enter the password again to retry.`);
  }
});

// ---- this Pi: SSH command, clock ----
$("#ssh-copy").addEventListener("click", async () => {
  const cmd = sshTarget();
  if (!cmd) return;
  try { await navigator.clipboard.writeText(cmd); toast(`Copied: ${cmd}`); }
  catch { toast(cmd); }                          // no clipboard access: show it instead
});

$("#clock-sync").addEventListener("click", async () => {
  try {
    const r = await app.link.request("clock", { now_ms: Date.now() });
    app.clock = { ...app.clock, synced: r.clock.synced, source: r.clock.source };
    toast(r.clock.set ? "Pi clock set from this phone" : `Not changed: ${r.clock.reason}`);
  } catch (e) { toast(e.message, true); }
  renderSettings();
});

// ---- uploads ----
async function uploadRequest(cmd, args) {
  app.syncBusy = true;
  renderSettings();
  try {
    const r = await app.link.request(cmd, args);
    app.sync = r.sync;
    return r;
  } catch (e) {
    toast(e.message, true);
    return null;
  } finally {
    app.syncBusy = false;
    renderSettings();                              // also puts a refused switch back
    renderDash();
  }
}

$("#up-auto").addEventListener("change", async (e) => {
  const auto = e.target.checked;
  if (await uploadRequest("upload", { auto })) toast(auto ? "Automatic uploads on" : "Automatic uploads off: tap Upload now to upload");
});

$("#up-publish").addEventListener("change", async (e) => {
  const publish = e.target.checked;
  if (await uploadRequest("upload", { publish })) toast(publish ? "New drives go on the analyzer" : "New drives stay private");
});

$("#up-now").addEventListener("click", async () => {
  if (await uploadRequest("upload_now")) toast("Uploading finished drives…");
});

// ---- power ----
async function power(action) {
  try {
    await app.link.request("power", { action });
    toast(action === "shutdown"
      ? "Shutting down… The Pi is off in a few seconds and starts again next time you turn the key."
      : "Restarting… Reconnect in about a minute.");
  } catch (e) { toast(e.message, true); }
}

$("#pi-restart").addEventListener("click", async () => {
  if (await confirmBox("Restart the Pi? Logging pauses for about a minute: the drive being logged is closed cleanly, and a new file starts after the restart.", "Restart")) power("reboot");
});

$("#pi-shutdown").addEventListener("click", async () => {
  if (await confirmBox("Shut the Pi down? It powers off and stays off until the car's power comes back (next time you turn the key). The drive being logged is closed cleanly.", "Shut down")) power("shutdown");
});

// Refresh the Wi-Fi state while the Settings tab is on screen: every 5 s, every 2 s after a connect.
setInterval(async () => {
  if (app.tab !== "settings" || document.hidden || !connected() || app.editing || netInFlight || !settingsSupported()) return;
  const now = performance.now();
  if (now - netLast < (now < app.netFastUntil ? NET_FAST_MS : NET_EVERY_MS)) return;
  netInFlight = true;
  netLast = now;
  try { await netRequest("net", {}, true); } finally { netInFlight = false; }
}, 1000);

// ---------- start ----------

$(".tabs").addEventListener("click", (e) => {
  const tab = e.target.closest(".tab");
  if (tab) showTab(tab.id.slice(4));        // "tab-live" -> "live"
});
setInterval(() => { if (!document.hidden) renderLink(); }, 1000);   // "last reply 3 s ago"
showTab(app.tab);
if (DEBUG) {
  $("#debug-card").hidden = false;
  $("#debug-copy").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(debugLines.join("\n")); toast("Debug log copied"); }
    catch { toast("Couldn't copy: select the text instead", true); }
  });
  dbg(`page loaded: ${navigator.userAgent}`);
}
if (!("bluetooth" in navigator)) $("#no-bt").hidden = false;
if (new URLSearchParams(location.search).has("demo")) { $("#no-bt").hidden = true; connect(true); }
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && app.link && app.link.connected && !app.editing) call("status");
});
if ("serviceWorker" in navigator && location.protocol === "https:") {
  navigator.serviceWorker.register("sw.js").catch(() => {});
}
render();
