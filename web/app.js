// CarPi drive log. Data comes pre-analyzed from analysis/build_site.py;
// this file only renders it. No analysis happens in the browser.
// The page tells the story first (hero totals, the finding, the checks), then the explorer.

const SIGNALS = {
  speed_mph:  { name: "Speed",           unit: "mph", digits: 0 },
  rpm:        { name: "Engine speed",    unit: "rpm", digits: 0 },
  boost_psi:  { name: "Boost",           unit: "psi", digits: 1 },
  trim_pct:   { name: "Total fuel trim", unit: "%",   digits: 1, zero: true },
  load_pct:   { name: "Engine load",     unit: "%",   digits: 0 },
  timing_deg: { name: "Ignition timing", unit: "°",   digits: 1, zero: true },
  lambda:     { name: "Lambda",          unit: "",    digits: 3 },
  pedal_pct:  { name: "Pedal",           unit: "%",   digits: 0 },
  rail_bar:   { name: "Fuel rail",       unit: "bar", digits: 0 },
  coolant_c:  { name: "Coolant",         unit: "°C",  digits: 0 },
};
const DEFAULT_SIGNALS = ["speed_mph", "rpm", "boost_psi", "trim_pct"];
const PANEL_HEIGHT = 118;
const AXIS_HEIGHT = 28;
const HOT_TRIM = 3;   // a fuel-trim band at or past ±3% is drawn in red
const UNIT_GAP = (unit) => (unit === "" || unit === "%" || unit === "°" ? "" : " ");
const SVG_NS = "http://www.w3.org/2000/svg";

const $ = (id) => document.getElementById(id);
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const num = (v, digits = 0) =>
  new Intl.NumberFormat("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(v);
const signed = (v, digits = 1) => (v > 0 ? "+" : v < 0 ? "−" : "") + num(Math.abs(v), digits);
const plural = (n, word) => `${num(n)} ${word}${n === 1 ? "" : "s"}`;
const sum = (items, value) => items.reduce((total, item) => total + value(item), 0);
const fmtSpan = (s) => (s >= 3600 ? `${num(s / 3600, 1)} h` : `${num(s)} s`);
const fmtDate = (iso) =>
  new Date(`${iso}T12:00:00Z`).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const fmtClock = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const el = (tag, attrs = {}, ...children) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else node.setAttribute(k, v);
  }
  node.append(...children.filter((c) => c != null));
  return node;
};

const state = {
  site: null,          // drives.json
  all: null,           // all.json: the story from every drive; null = the curated drives tell it
  cache: new Map(),    // id -> per-drive json, once it has loaded
  pull: 0,             // the dyno pull shown (index into the drive's pulls) ...
  pullFor: null,       // ... and the drive it belongs to
  pending: new Map(),  // id -> its request, so the story and the explorer fetch a drive once
  driveId: null,
  signals: [...DEFAULT_SIGNALS],
  steady: true,
  plots: [],
};

// ---------- data ----------

async function getJSON(path) {
  const res = await fetch(path);
  if (!res.ok) throw new Error(`${path}: HTTP ${res.status}`);
  return res.json();
}

function loadDrive(id) {
  if (!state.pending.has(id)) {
    state.pending.set(id, getJSON(`data/${id}.json`).then(
      (drive) => { state.cache.set(id, drive); return drive; },
      (err) => { state.pending.delete(id); throw err; }));   // a later click can retry
  }
  return state.pending.get(id);
}

// all.json, the story from every published drive. Missing or malformed: null, and the
// curated drives tell the story as before (no error shown; the explorer doesn't need it).
async function loadStory() {
  try {
    const all = await getJSON("data/all.json");
    const ok = all?.totals?.drives > 0 && [all.groups, all.points, all.checks].every(Array.isArray);
    return ok ? all : null;
  } catch (err) {
    console.warn("Telling the story from the featured drives:", err);
    return null;
  }
}

const currentMeta = () => state.site.drives.find((d) => d.id === state.driveId);
const currentDrive = () => state.cache.get(state.driveId);   // undefined while its JSON loads
const storyMeta = () => state.site.drives[0];                // the story is told from the first drive
const driveFromHash = () => {
  const id = decodeURIComponent(location.hash.slice(1));
  return state.site.drives.some((d) => d.id === id) ? id : null;
};

function groupDrives(drives) {
  const groups = new Map();   // manifest order, drives with the same group side by side
  for (const d of drives) {
    if (!groups.has(d.group)) groups.set(d.group, []);
    groups.get(d.group).push(d);
  }
  return [...groups];
}

// Checks that ran (pass true or false) count; checks that couldn't run are reported apart.
function checkTally(drives) {
  let passed = 0;
  let total = 0;
  let notRun = 0;
  for (const d of drives) {
    for (const c of d.checks) {
      if (c.pass == null) notRun += 1;
      else {
        total += 1;
        if (c.pass === true) passed += 1;
      }
    }
  }
  return { passed, total, notRun };
}

// ---------- shared pieces ----------

// Horizontal bars around a zero line. `scaleBands` fixes the axis, so switching
// "steady state only" doesn't rescale the bars.
function bandRows(bands, scaleBands) {
  const values = scaleBands.map((b) => b.total_pct ?? 0);
  const lo = Math.min(0, ...values);
  const hi = Math.max(10, ...values);
  const span = hi - lo;
  const zero = (-lo / span) * 100;
  return bands.map((b) => {
    const v = b.total_pct;
    const track = el("div", { class: "band-track", style: `--zero:${zero}%` });
    if (v != null) {
      const w = (Math.abs(v) / span) * 100;
      const left = v >= 0 ? zero : zero - w;
      track.append(el("div", { class: `band-bar${Math.abs(v) >= HOT_TRIM ? " hot" : ""}`,
        style: `left:${left}%;width:${Math.max(w, 0.6)}%` }));
    }
    return el("div", { class: `band${v == null ? " band--empty" : ""}` },
      el("div", { class: "band-label" }, `${b.label} rpm`, el("small", { text: `${fmtSpan(b.seconds)} in band` })),
      track,
      el("div", { class: "band-value", text: v == null ? "no data" : `${signed(v)}%` }));
  });
}

function checkItem(c) {
  const [mark, kind, label] =
    c.pass === true ? ["✓", "", "pass"] : c.pass === false ? ["✕", " fail", "fail"] : ["–", " skip", "not run"];
  return el("li", { class: `check${c.pass === false ? " check--fail" : ""}` },
    el("span", { class: `check-icon${kind}`, role: "img", "aria-label": label, text: mark }),
    el("div", { class: "check-body" },
      el("span", { class: "check-name", text: c.name }),
      el("span", { class: "check-measured", text: c.measured }),
      el("span", { class: "check-ref", text: c.reference })));
}

// One check across every drive: on how many of the drives it could run on it passed
function tallyItem(c) {
  const ran = c.passed + c.failed;
  const [mark, kind, label] = ran === 0 ? ["–", " skip", "not run"]
    : c.failed ? ["✕", " fail", `failed on ${plural(c.failed, "drive")}`] : ["✓", "", "passed on every drive"];
  const measured = ran === 0 ? "No drive had the data for it"
    : `${num(c.passed)} of ${plural(ran, "drive")}` + (c.not_run ? ` · ${num(c.not_run)} not run` : "");
  return el("li", { class: "check" },
    el("span", { class: `check-icon${kind}`, role: "img", "aria-label": label, text: mark }),
    el("div", { class: "check-body" },
      el("span", { class: "check-name" }, c.name,
        c.failed ? el("span", { class: "check-failed", text: ` · ${num(c.failed)} failed` }) : null),
      el("span", { class: "check-measured", text: measured }),
      el("span", { class: "check-ref", text: c.reference })));
}

// ---------- story ----------

function setTotal(id, text) {
  const dd = $(id);
  dd.textContent = text;
  dd.dataset.value = text;   // site.js counts up to this when shifting into Sport
}

// The story's numbers: every drive when all.json loaded, else the curated drives
function storyNumbers() {
  if (state.all) {
    const { totals, checks } = state.all;
    const passed = sum(checks, (c) => c.passed);
    return { drives: totals.drives, miles: totals.miles, samples: totals.samples, latest: totals.latest,
      passed, total: passed + sum(checks, (c) => c.failed), notRun: sum(checks, (c) => c.not_run) };
  }
  const drives = state.site.drives;
  return { drives: drives.length, miles: sum(drives, (d) => d.summary.distance_mi),
    samples: sum(drives, (d) => d.summary.samples), latest: drives.map((d) => d.date).sort().at(-1),
    ...checkTally(drives) };
}

function renderTotals(n) {
  setTotal("total-drives", num(n.drives));
  setTotal("total-miles", `${num(n.miles, n.miles >= 100 ? 0 : 1)} mi`);
  setTotal("total-samples", num(n.samples));
  setTotal("total-checks", `${n.passed}/${n.total}`);
}

function renderStatus(n) {
  $("status-text").textContent = state.all
    ? `${plural(n.drives, "drive")} logged · ${num(n.miles)} mi · latest ${fmtDate(n.latest)}`
    : `${plural(n.drives, "drive")} published · ${num(n.miles, 1)} mi logged · latest ${fmtDate(n.latest)}`;
}

// Scroll to the explorer showing this drive
function showDrive(id) {
  selectDrive(id, true);
  $("drives").scrollIntoView();
}

// First group, then the next group or the "upcoming" placeholder: before and after the repair
function renderTimeline() {
  const [first, next] = groupDrives(state.site.drives);
  const step = ([label, drives]) => {
    const link = el("a", { class: "timeline-step", href: `#${drives[0].id}` },
      `${label || "Drives"} `, el("span", { class: "timeline-count", text: plural(drives.length, "drive") }));
    link.addEventListener("click", (event) => { event.preventDefault(); showDrive(drives[0].id); });
    return link;
  };
  const steps = [step(first)];
  if (next) steps.push(step(next));
  else if (state.site.upcoming) {
    steps.push(el("span", { class: "timeline-step is-pending" },
      `${state.site.upcoming} `, el("span", { class: "timeline-count", text: "coming soon" })));
  }
  $("timeline").replaceChildren(...steps.map((s) => el("li", {}, s)));
}

// ---------- story: idle fuel trim, drive by drive ----------

const dayNum = (iso) => Date.parse(`${iso}T00:00:00Z`) / 86400000;
const isoDay = (date) => date.toISOString().slice(0, 10);
const fmtDay = (iso) =>
  new Date(`${iso}T12:00:00Z`).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
const svgEl = (tag, attrs = {}, text = null) => {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (text != null) node.textContent = text;
  return node;
};

// Words into lines of at most `width` characters (a longer word gets a line of its own)
function wrapWords(text, width) {
  const lines = [];
  for (const word of text.split(/\s+/)) {
    const last = lines.at(-1);
    if (last && last.length + 1 + word.length <= width) lines[lines.length - 1] = `${last} ${word}`;
    else lines.push(word);
  }
  return lines;
}

// One dot per drive with a warm idle: x its date, y its idle fuel trim, red before the repair.
// While the repair is still to come, the right of the chart is held for it. Colors come from
// CSS classes, so a Drive/Sport shift needs no redraw.
function renderIdleChart() {
  const { points, groups } = state.all;
  const figure = $("idle-chart");
  const svg = $("idle-plot");
  const W = figure.clientWidth || 640;
  const H = W < 640 ? 180 : 240;
  const pad = { top: 12, right: 8, bottom: 28, left: 40 };
  const plotW = W - pad.left - pad.right;
  const plotH = H - pad.top - pad.bottom;
  const waiting = Boolean(state.site.upcoming) && groups.slice(1).every((g) => g.drives === 0);
  const dataW = waiting ? plotW * (W < 640 ? 0.66 : 0.78) : plotW;
  const d0 = dayNum(points[0][0]);
  const d1 = dayNum(points.at(-1)[0]);
  const x = (iso) => pad.left + (d1 > d0 ? ((dayNum(iso) - d0) / (d1 - d0)) * dataW : dataW / 2);
  const values = points.map((p) => p[1]);
  const step = Math.max(...values) - Math.min(0, ...values) > 15 ? 5 : 3;   // 3% lines match the red bands
  const lo = Math.min(0, Math.floor(Math.min(...values) / step) * step);
  const hi = Math.max(step, Math.ceil(Math.max(...values) / step) * step);
  const y = (v) => pad.top + ((hi - v) / (hi - lo)) * plotH;
  const nodes = [];

  for (let v = lo; v <= hi; v += step) {   // gridlines, the zero line dashed
    nodes.push(svgEl("line", { class: v === 0 ? "zero" : "grid", x1: pad.left, x2: W - pad.right, y1: y(v), y2: y(v) }));
    nodes.push(svgEl("text", { class: "tick", x: pad.left - 8, y: y(v) + 4, "text-anchor": "end" }, `${signed(v, 0)}%`));
  }

  // dates: the 1st of each month, plus the first drive's date when it has room
  const months = [];
  const first = new Date(`${points[0][0]}T00:00:00Z`);
  for (let m = new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth() + 1, 1)); dayNum(isoDay(m)) <= d1;
    m.setUTCMonth(m.getUTCMonth() + 1)) months.push(isoDay(m));
  const ticks = !months.length || x(months[0]) - x(points[0][0]) >= 52 ? [points[0][0], ...months] : months;
  let lastX = -Infinity;
  for (const t of ticks) {
    if (x(t) - lastX < 52) continue;
    lastX = x(t);
    nodes.push(svgEl("text", { class: "tick", x: lastX, y: H - 8, "text-anchor": "middle" }, fmtDay(t)));
  }

  if (waiting) {   // the space held for the drives after the repair
    const left = pad.left + dataW + 16;
    const width = W - pad.right - left;
    const cx = left + width / 2;
    nodes.push(svgEl("rect", { class: "pending", x: left, y: pad.top, width, height: plotH }));
    const lines = [...wrapWords(state.site.upcoming, Math.max(6, Math.floor((width - 12) / 7))), "coming soon"];
    const label = svgEl("text", { class: "pending-label", x: cx, y: pad.top + plotH / 2, "text-anchor": "middle" });
    lines.forEach((line, i) =>
      label.append(svgEl("tspan", { x: cx, dy: i ? "1.3em" : `${-(lines.length - 1) * 0.65 + 0.35}em` }, line)));
    nodes.push(label);
  }

  const r = W < 640 ? 3 : 3.5;
  for (const [date, trim, group, minutes] of points) {
    const dot = svgEl("circle", { class: group ? "dot dot--after" : "dot", cx: x(date).toFixed(1), cy: y(trim).toFixed(1), r });
    dot.append(svgEl("title", {}, `${fmtDate(date)} · ${signed(trim)}% at idle · ${minutes} min`));
    nodes.push(dot);
  }

  const sorted = [...values].sort((a, b) => a - b);
  const pct = (q) => sorted[Math.min(sorted.length - 1, Math.floor(q * sorted.length))];
  svg.setAttribute("aria-label", `Idle fuel trim for ${plural(points.length, "drive")}, ` +
    `${fmtDay(points[0][0])} to ${fmtDay(points.at(-1)[0])}, mostly between ${signed(pct(0.1), 0)}% and ${signed(pct(0.9), 0)}%` +
    (waiting ? `. ${state.site.upcoming}: coming soon.` : "."));
  $("idle-caption").textContent = `Idle fuel trim, drive by drive · ${plural(points.length, "drive")} with a warm idle`;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("height", H);
  svg.replaceChildren(...nodes);
}

// ---------- story: health over time ----------

const HEALTH_RECENT = 5;   // the latest drives the verdict is about (carpi_app/health.py RECENT)

// One small chart per measure in all.json "health": a dot per drive by date (the latest ones in red),
// the car's normal band and the verdict. All charts share one date axis, so they line up.
function renderHealthCharts() {
  const grid = $("health-charts");
  if (!grid) return;
  const charts = Array.isArray(state.all?.health) ? state.all.health.filter((h) => h.points?.length) : [];
  if (!charts.length) {
    grid.replaceChildren(el("p", { class: "note", text: "The health charts appear once drives have been analyzed." }));
    return;
  }
  const days = charts.flatMap((h) => h.points.map((p) => dayNum(p[0])));
  const span = [Math.min(...days), Math.max(...days)];
  const figures = charts.map((h) => {
    const svg = svgEl("svg", { class: "health-plot", role: "img", focusable: "false" });
    const flagged = h.flag === "higher" || h.flag === "lower";
    const figure = el("figure", { class: "health-chart" },
      el("figcaption", { class: "evidence-caption", text: h.label }),
      el("p", { class: `health-verdict${flagged ? " is-flagged" : ""}`, text: h.verdict }), svg);
    return { figure, svg, h };
  });
  grid.replaceChildren(...figures.map((f) => f.figure));
  let width = 0;
  new ResizeObserver(() => {
    if (grid.clientWidth === width) return;
    width = grid.clientWidth;
    for (const f of figures) drawHealthChart(f.svg, f.h, span, f.figure.clientWidth || 300);
  }).observe(grid);
}

// Round gridline values (steps of 1, 2, 2.5 or 5 x 10^n) covering lo..hi, about `count` steps apart
function niceTicks(lo, hi, count = 3) {
  const raw = (hi - lo) / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const mult = [1, 2, 2.5, 5, 10].find((m) => m * mag >= raw - 1e-12);
  const step = mult * mag;
  const start = Math.floor(lo / step + 1e-9) * step;
  const end = Math.ceil(hi / step - 1e-9) * step;
  const ticks = [];
  for (let v = start; v <= end + step / 2; v += step) ticks.push(Math.round(v / step) * step);
  const digits = Math.max(0, -Math.floor(Math.log10(step) + 1e-9) + (mult === 2.5 ? 1 : 0));
  return { ticks, digits };
}

function drawHealthChart(svg, h, [d0, d1], W) {
  const H = 150;
  const pad = { top: 8, right: 8, bottom: 22, left: 44 };
  const plotW = W - pad.left - pad.right;
  const plotH = H - pad.top - pad.bottom;
  const values = h.points.map((p) => p[1]);
  let lo = Math.min(...values, ...(h.band ?? []));
  let hi = Math.max(...values, ...(h.band ?? []));
  if (hi - lo < 1e-9) { lo -= 1; hi += 1; }
  if (Math.min(...values) >= 0) lo = Math.max(lo, 0);
  const { ticks, digits } = niceTicks(lo, hi);
  lo = ticks[0];
  hi = ticks.at(-1);
  const x = (iso) => pad.left + (d1 > d0 ? ((dayNum(iso) - d0) / (d1 - d0)) * plotW : plotW / 2);
  const y = (v) => pad.top + ((hi - v) / (hi - lo)) * plotH;
  const unit = h.unit ? `${UNIT_GAP(h.unit)}${h.unit}` : "";
  const nodes = [];
  if (h.band) {
    nodes.push(svgEl("rect", { class: "band", x: pad.left, width: plotW, y: y(h.band[1]),
      height: Math.max(1, y(h.band[0]) - y(h.band[1])) }));
  }
  for (const v of ticks) {
    nodes.push(svgEl("line", { class: "grid", x1: pad.left, x2: W - pad.right, y1: y(v), y2: y(v) }));
    nodes.push(svgEl("text", { class: "tick", x: pad.left - 6, y: y(v) + 4, "text-anchor": "end" }, num(v, digits)));
  }
  const first = isoDay(new Date(d0 * 86400000));
  const last = isoDay(new Date(d1 * 86400000));
  nodes.push(svgEl("text", { class: "tick", x: pad.left, y: H - 4, "text-anchor": "start" }, fmtDay(first)));
  if (d1 > d0) nodes.push(svgEl("text", { class: "tick", x: W - pad.right, y: H - 4, "text-anchor": "end" }, fmtDay(last)));
  const recentFrom = h.points.length - HEALTH_RECENT;
  h.points.forEach(([date, value, , temp], i) => {
    const dot = svgEl("circle", { class: i >= recentFrom ? "dot dot--recent" : "dot",
      cx: x(date).toFixed(1), cy: y(value).toFixed(1), r: 3 });
    const outside = temp == null ? "" : ` · ${Math.round(temp) || 0} °C outside`;   // never "-0"
    dot.append(svgEl("title", {}, `${fmtDate(date)} · ${num(value, h.digits)}${unit}${outside}`));
    nodes.push(dot);
  });
  svg.setAttribute("aria-label", `${h.label}, ${plural(h.points.length, "drive")}: ${h.verdict}.`);
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("height", H);
  svg.replaceChildren(...nodes);
}

// Show the chart in place of the before/after steps, and redraw it when its width changes
function watchIdleChart() {
  $("timeline")?.remove();
  const figure = $("idle-chart");
  figure.hidden = false;
  let width = 0;
  new ResizeObserver(() => {
    if (figure.clientWidth === width) return;
    width = figure.clientWidth;
    renderIdleChart();
  }).observe(figure);
}

// The statement and the bands chart, from fuel trim by rpm band (steady state)
function renderFinding(bands, caption) {
  const idle = bands[0].total_pct;
  if (idle != null) $("finding-idle").textContent = `${signed(idle)}% fuel at idle.`;
  const driving = bands.slice(1).map((b) => Math.abs(b.total_pct ?? 0));
  if (driving.length) {
    const worst = Math.max(...driving);
    $("finding-driving").textContent = worst < 1 ? "Under 1% while driving."
      : worst < 1.5 ? "About 1% while driving." : `${num(worst, 1)}% or less while driving.`;
  }
  $("evidence-caption").textContent = caption;
  $("story-bands").replaceChildren(...bandRows(bands, bands));
}

// The finding from every drive in the first group (before the repair)
function renderPooledFinding(group) {
  renderFinding(group.bands, `All ${plural(group.drives, "drive")} before the repair · fuel trim by engine speed, warm engine`);
  const lead = $("finding-lead");   // absent on a cached older page
  if (lead) lead.textContent = `Across ${plural(group.drives, "drive")} and ${num(group.miles)} miles, the engine computer adds fuel`;
}

function renderStoryChecks(n, meta) {
  $("checks-headline").textContent =
    `${num(n.passed)} of ${num(n.total)} checks passed across ${plural(n.drives, "drive")}` +
    (n.notRun ? ` (${num(n.notRun)} not run)` : "");
  const scope = $("checks-scope");   // absent on a cached older page
  if (state.all) {
    if (scope) scope.textContent = "Shown here: each check across every drive logged so far. The drives in the explorer below show their own results.";
    $("story-checks").replaceChildren(...state.all.checks.map(tallyItem));
  } else {
    $("checks-drive").textContent = meta.title;
    $("story-checks").replaceChildren(...meta.checks.map(checkItem));
  }
}

// The story drive's speed as one thin line along the bottom of the hero
function renderHeroLine(drive) {
  const svg = $("hero-line");
  const { t, speed_mph: speed } = drive.trace;
  const known = speed.filter((v) => v != null);
  if (known.length < 2) return;
  const W = 1440;
  const H = 120;
  const PAD = 8;
  const top = Math.max(...known) || 1;
  const t0 = t[0];
  const span = t.at(-1) - t0 || 1;
  let d = "";
  let penDown = false;
  speed.forEach((v, i) => {
    if (v == null) { penDown = false; return; }   // a gap in the log starts a new stroke
    const x = ((t[i] - t0) / span) * W;
    const y = H - PAD - (v / top) * (H - 2 * PAD);
    d += `${penDown ? "L" : "M"}${x.toFixed(1)} ${y.toFixed(1)}`;
    penDown = true;
  });
  const path = (cls) => {
    const p = document.createElementNS(SVG_NS, "path");
    p.setAttribute("class", cls);
    p.setAttribute("d", d);
    p.setAttribute("pathLength", "1");
    return p;
  };
  svg.replaceChildren(path("line"), path("trace-run"));
  svg.classList.add("draw");
  // two frames, so the undrawn state paints before the line traces itself
  requestAnimationFrame(() => requestAnimationFrame(() => svg.classList.add("is-in")));
}

// ---------- explorer: drive cards and stats ----------

function renderDriveStats(meta, drive) {
  const s = meta.summary;
  const steady = drive.bands.steady;
  const elsewhere = Math.max(0, ...steady.slice(1).map((b) => Math.abs(b.total_pct ?? 0)));
  const tiles = [
    { label: "Distance", value: `${num(s.distance_mi, 1)} mi`, sub: `${num(s.duration_s / 60, 1)} min logged` },
    { label: "Samples", value: num(s.samples), sub: `${num(s.samples / s.duration_s, 1)} per second` },
    { label: "Peak boost", value: s.peak_boost_psi == null ? "–" : `${num(s.peak_boost_psi, 1)} psi`,
      sub: s.peak_boost_rpm == null ? "" : `at ${num(s.peak_boost_rpm)} rpm` },
    { label: "Idle fuel trim", value: s.idle_trim_pct == null ? "–" : `${signed(s.idle_trim_pct)}%`,
      sub: `${num(elsewhere, 1)}% or less while driving`, accent: Math.abs(s.idle_trim_pct ?? 0) >= HOT_TRIM },
  ];
  $("stats").replaceChildren(...tiles.map((tile) =>
    el("div", { class: "stat" },
      el("div", { class: "stat-label", text: tile.label }),
      el("div", { class: `stat-value${tile.accent ? " stat-value--accent" : ""}`, text: tile.value }),
      el("div", { class: "stat-sub", text: tile.sub }))));
  $("drive-finding").textContent = meta.finding;
  $("drive-finding").hidden = !meta.finding;
}

function driveCard(d) {
  const btn = el("button", { class: "drive", type: "button", "aria-pressed": String(d.id === state.driveId) },
    // a grouped card's heading already says what the tag would
    el("span", { class: "drive-title", text: d.title }, d.tag && !d.group ? el("span", { class: "badge", text: d.tag }) : null),
    el("span", { class: "drive-meta", text: `${fmtDate(d.date)} · ${num(d.summary.duration_s / 60, 1)} min · ${num(d.summary.distance_mi, 1)} mi` }),
    d.note ? el("span", { class: "drive-note", text: d.note }) : null);
  btn.addEventListener("click", () => selectDrive(d.id, true));
  return btn;
}

function driveGroup(label, cards) {
  return el("div", { class: "drive-group", role: "group", "aria-label": label || "Drives" },
    label ? el("h3", { class: "drive-group-label", text: label }) : null,
    el("div", { class: "drives" }, ...cards));
}

function renderDriveCards() {
  const blocks = groupDrives(state.site.drives).map(([label, drives]) => driveGroup(label, drives.map(driveCard)));
  if (state.site.upcoming) {
    blocks.push(driveGroup(state.site.upcoming, [
      el("div", { class: "drive drive--upcoming", "aria-disabled": "true" },
        el("span", { class: "drive-title", text: "Coming soon" }),
        el("span", { class: "drive-note", text: "Logged after the repair, for a before/after comparison." }))]));
  }
  $("drive-list").replaceChildren(...blocks);
}

// ---------- explorer: signal trace ----------

function renderSignalChips() {
  $("signals").replaceChildren(...Object.entries(SIGNALS).map(([key, sig]) => {
    const chip = el("button", { class: "chip", type: "button", "aria-pressed": String(state.signals.includes(key)), text: sig.name });
    chip.addEventListener("click", () => {
      const on = state.signals.includes(key);
      if (on && state.signals.length === 1) return;   // keep at least one panel
      state.signals = on ? state.signals.filter((k) => k !== key)
                         : Object.keys(SIGNALS).filter((k) => k === key || state.signals.includes(k));
      renderSignalChips();
      const drive = currentDrive();
      if (drive) renderTrace(drive);   // still loading: selectDrive renders with the new signals
    });
    return chip;
  }));
}

function setReadout(trace, idx) {
  const out = $("readout");
  if (idx == null) { out.innerHTML = "&nbsp;"; return; }
  out.replaceChildren(el("span", { text: `${fmtClock(trace.t[idx])}  ` }), ...state.signals.flatMap((key, i) => {
    const v = trace[key][idx];
    const sig = SIGNALS[key];
    const value = v == null ? "–" : `${num(v, sig.digits)}${UNIT_GAP(sig.unit)}${sig.unit}`;
    return [i ? el("span", { text: " · " }) : null, `${sig.name.toLowerCase()} ${value}`];
  }).filter(Boolean));
}

function renderTrace(drive) {
  state.plots.forEach((p) => p.destroy());
  state.plots = [];
  const box = $("trace");
  box.replaceChildren();
  const { trace } = drive;
  const width = box.clientWidth;
  // canvas colours come from the theme tokens, read fresh on every render (Drive or Sport)
  const colors = { accent: css("--red"), text: css("--muted"), line: css("--hair"), muted: css("--faint") };
  const font = `12px ${css("--mono")}`;
  let syncing = false;

  state.signals.forEach((key, i) => {
    const sig = SIGNALS[key];
    const last = i === state.signals.length - 1;
    const panel = el("div", { class: "panel", role: "img",
      "aria-label": `${sig.name} over the drive${sig.unit ? `, in ${sig.unit}` : ""}` },
      el("div", { class: "panel-title" }, `${sig.name} `, el("span", { text: sig.unit })));
    box.append(panel);
    const opts = {
      width,
      height: PANEL_HEIGHT + (last ? AXIS_HEIGHT : 0),
      padding: [18, 8, last ? 0 : 8, 0],
      legend: { show: false },
      cursor: {
        sync: { key: "carpi" },
        y: false,
        drag: { x: true, y: false, setScale: true },
        points: { size: 7, fill: colors.accent, stroke: colors.accent },
      },
      scales: { x: { time: false } },
      series: [{}, { stroke: colors.accent, width: 1.6, spanGaps: false, points: { show: false } }],
      axes: [
        { show: last, stroke: colors.text, grid: { show: false }, ticks: { show: false }, size: AXIS_HEIGHT,
          incrs: [15, 30, 60, 120, 180, 300, 600, 900, 1800, 3600],
          font, values: (u, vals) => vals.map(fmtClock) },
        { stroke: colors.text, grid: { stroke: colors.line, width: 1 }, ticks: { show: false }, size: 52,
          font, values: (u, vals) => vals.map((v) => num(v, Math.abs(v) < 10 && v % 1 ? 1 : 0)) },
      ],
      hooks: {
        setCursor: [(u) => setReadout(trace, u.cursor.idx)],
        setScale: [(u, scaleKey) => {
          if (scaleKey !== "x" || syncing) return;
          syncing = true;
          const { min, max } = u.scales.x;
          state.plots.forEach((p) => p !== u && p.setScale("x", { min, max }));
          syncing = false;
        }],
        draw: sig.zero ? [(u) => {
          const y = Math.round(u.valToPos(0, "y", true));
          if (y < u.bbox.top || y > u.bbox.top + u.bbox.height) return;
          const ctx = u.ctx;
          ctx.save();
          ctx.strokeStyle = colors.muted;
          ctx.setLineDash([4, 4]);
          ctx.beginPath();
          ctx.moveTo(u.bbox.left, y);
          ctx.lineTo(u.bbox.left + u.bbox.width, y);
          ctx.stroke();
          ctx.restore();
        }] : [],
      },
    };
    state.plots.push(new uPlot(opts, [trace.t, trace[key]], panel));
  });
}

// ---------- explorer: fuel trim and checks ----------

function renderBands(drive) {
  $("trim-caption").textContent = state.steady
    ? "Warm engine, closed loop. Positive means the ECU is adding fuel to compensate; a healthy engine sits near zero in every band."
    : "Every moment the engine was running, including warm-up and enrichment, so the picture is noisier.";
  $("bands").replaceChildren(...bandRows(drive.bands[state.steady ? "steady" : "all"],
    [...drive.bands.steady, ...drive.bands.all]));
}

function renderChecks(meta) {
  $("checks-list").replaceChildren(...meta.checks.map(checkItem));
}

// ---------- explorer: virtual dyno ----------

const ORDINAL = ["", "1st", "2nd", "3rd", "4th", "5th", "6th"];
const pullName = (p) => `${ORDINAL[p.gear]} gear, ${num(p.rpm[0])}–${num(p.rpm.at(-1))} rpm`;

// The drive's full-throttle pulls (carpi_app/dyno.py): a chip per pull when there are several, and
// engine power and torque against rpm for the chosen one. Hidden for a drive without a pull (and on
// a cached older page without the block, or an older drive file without "dyno").
function renderDyno(drive) {
  const block = $("dyno-block");
  if (!block) return;
  const pulls = drive.dyno?.pulls ?? [];
  block.hidden = !pulls.length;
  if (!pulls.length) return;
  // the widest rpm range first: the most complete curve
  const order = pulls.map((p, i) => i).sort((a, b) =>
    (pulls[b].rpm.at(-1) - pulls[b].rpm[0]) - (pulls[a].rpm.at(-1) - pulls[a].rpm[0]));
  if (state.pullFor !== state.driveId || !order.includes(state.pull)) {   // a new drive: its widest pull
    state.pull = order[0];
    state.pullFor = state.driveId;
  }
  $("dyno-pulls").replaceChildren(...(pulls.length > 1 ? order.map((i) => {
    const chip = el("button", { class: "chip", type: "button", "aria-pressed": String(i === state.pull), text: pullName(pulls[i]) });
    chip.addEventListener("click", () => { state.pull = i; renderDyno(drive); });
    return chip;
  }) : []));
  const p = pulls[state.pull];
  $("dyno-caption").textContent = `Full throttle in ${pullName(p)}: about ${num(p.peak_hp[0])} hp at ` +
    `${num(p.peak_hp[1])} rpm and ${num(p.peak_tq[0])} lb-ft at ${num(p.peak_tq[1])} rpm at the crank, ` +
    `in ${num(p.air_c)} °C air (standard-weather factor ×${num(p.sae, 2)}).` +
    (p.method === "accel" ? " Measured with the motion sensor, which corrects for hills" +
      (p.check ? ` (speed alone said ${num(p.check.speed_peak_hp)} hp).` : ".") : "");
  $("dyno-note").textContent = drive.dyno.note;
  const svg = $("dyno-plot");
  if (!svg.dataset.watched) {   // redraw on width changes
    svg.dataset.watched = "1";
    let width = 0;
    new ResizeObserver(() => {
      if (svg.clientWidth === width) return;
      width = svg.clientWidth;
      const d = currentDrive();
      if (d?.dyno?.pulls?.length) drawDyno(svg, d.dyno.pulls[state.pull] ?? d.dyno.pulls[0]);
    }).observe(svg);
  }
  drawDyno(svg, p);
}

function drawDyno(svg, p) {
  const W = svg.clientWidth || 640;
  const H = W < 640 ? 220 : 300;
  const pad = { top: 12, right: 12, bottom: 30, left: 44 };
  const plotW = W - pad.left - pad.right;
  const plotH = H - pad.top - pad.bottom;
  const all = [...p.hp, ...p.tq];
  const { ticks, digits } = niceTicks(0, Math.max(...all));
  const x0 = Math.floor(p.rpm[0] / 500) * 500;
  const x1 = Math.ceil(p.rpm.at(-1) / 500) * 500;
  const x = (r) => pad.left + ((r - x0) / (x1 - x0)) * plotW;
  const y = (v) => pad.top + ((ticks.at(-1) - v) / ticks.at(-1)) * plotH;
  const nodes = [];
  for (const v of ticks) {
    nodes.push(svgEl("line", { class: "grid", x1: pad.left, x2: W - pad.right, y1: y(v), y2: y(v) }));
    nodes.push(svgEl("text", { class: "tick", x: pad.left - 6, y: y(v) + 4, "text-anchor": "end" }, num(v, digits)));
  }
  const step = (x1 - x0) / 500 > 8 ? 1000 : 500;
  for (let r = Math.ceil(x0 / step) * step; r <= x1; r += step) {
    nodes.push(svgEl("text", { class: "tick", x: x(r), y: H - 10, "text-anchor": "middle" }, num(r)));
  }
  for (const [key, cls, label] of [["tq", "line line--tq", "lb-ft"], ["hp", "line line--hp", "hp"]]) {
    const pts = p.rpm.map((r, i) => `${x(r).toFixed(1)},${y(p[key][i]).toFixed(1)}`).join(" ");
    nodes.push(svgEl("polyline", { class: cls, points: pts }));
    const peak = p[key === "hp" ? "peak_hp" : "peak_tq"];
    const dot = svgEl("circle", { class: `peak peak--${key}`, cx: x(peak[1]).toFixed(1), cy: y(peak[0]).toFixed(1), r: 3.5 });
    dot.append(svgEl("title", {}, `${num(peak[0])} ${label} at ${num(peak[1])} rpm`));
    nodes.push(dot);
    // labelled at the peak: torque above its dot, power below (below 5,252 rpm torque's curve is the higher)
    const px = Math.min(Math.max(x(peak[1]), pad.left + 40), W - pad.right - 40);
    nodes.push(svgEl("text", { class: `end-label end-label--${key}`, x: px, "text-anchor": "middle",
      y: y(peak[0]) + (key === "tq" ? -10 : 20) }, `${num(peak[0])} ${label}`));
  }
  svg.setAttribute("aria-label", `Estimated engine power and torque, ${pullName(p)}: peak ${num(p.peak_hp[0])} hp ` +
    `at ${num(p.peak_hp[1])} rpm and ${num(p.peak_tq[0])} lb-ft at ${num(p.peak_tq[1])} rpm.`);
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("height", H);
  svg.replaceChildren(...nodes);
}

// ---------- wiring ----------

// Created here rather than in index.html, so a cached older page still works with this script.
function driveError() {
  let node = $("drive-error");
  if (!node) {
    node = el("p", { class: "load-error", id: "drive-error", role: "alert" });
    node.hidden = true;
    $("drive-list").after(node);
  }
  return node;
}

async function selectDrive(id, updateHash) {
  const previous = state.driveId;
  state.driveId = id;
  renderDriveCards();
  let drive;
  try {
    drive = await loadDrive(id);
  } catch (err) {
    if (state.driveId !== id) return;   // a newer click already moved on
    if (!previous) throw err;           // first load: main() shows the explorer-level error
    console.error(err);
    state.driveId = previous;           // keep showing the drive that did load
    renderDriveCards();
    const title = state.site.drives.find((d) => d.id === id)?.title ?? "that drive";
    driveError().textContent = `Couldn't load “${title}”. Check your connection and try again.`;
    driveError().hidden = false;
    return;
  }
  if (state.driveId !== id) return;     // a newer click won
  driveError().hidden = true;
  if (updateHash) history.replaceState(null, "", `#${id}`);
  const meta = currentMeta();
  renderDriveStats(meta, drive);
  renderTrace(drive);
  renderBands(drive);
  renderDyno(drive);
  renderChecks(meta);
}

function showError(err) {
  console.error(err);
  $("status-text").textContent = "Couldn't load the drive data";
  $("explorer").replaceChildren(el("p", { class: "error", role: "alert",
    text: "The drive data didn't load. Try refreshing; if it keeps happening, the latest build may have failed." }));
}

async function main() {
  const allRequest = loadStory();   // in parallel with drives.json
  try {
    state.site = await getJSON("data/drives.json");
  } catch (err) {
    showError(err);   // the story text stays; its numbers stay "–"
    return;
  }
  state.all = await allRequest;
  const story = storyMeta();
  const numbers = storyNumbers();
  renderStatus(numbers);
  renderTotals(numbers);
  renderStoryChecks(numbers, story);
  const pooled = state.all?.groups[0]?.drives ? state.all.groups[0] : null;
  if (pooled) renderPooledFinding(pooled);
  if (state.all?.points.length && $("idle-plot")) watchIdleChart();
  else renderTimeline();
  renderHealthCharts();
  renderSignalChips();

  // The story drive's JSON feeds the hero line (and the finding, without all.json). If it fails,
  // the story text stays and the explorer reports the error.
  loadDrive(story.id).then((drive) => {
    if (!pooled) renderFinding(drive.bands.steady, `${story.title} drive · fuel trim by engine speed, warm engine`);
    renderHeroLine(drive);
  }, (err) => console.error(err));

  $("steady").addEventListener("change", (e) => {
    state.steady = e.target.checked;
    const drive = currentDrive();
    if (drive) renderBands(drive);   // still loading: selectDrive renders with the new setting
  });

  let width = $("trace").clientWidth;
  new ResizeObserver(() => {
    const box = $("trace");
    if (!box) return;   // showError() replaced the explorer
    const w = box.clientWidth;
    if (w === width) return;
    width = w;
    state.plots.forEach((p) => p.setSize({ width: w, height: p.height }));
  }).observe($("trace"));

  // site.js fires this on every shift; canvas charts don't follow CSS on their own
  document.addEventListener("modechange", () => {
    const drive = currentDrive();
    if (drive) renderTrace(drive);
  });

  window.addEventListener("hashchange", () => {
    const id = driveFromHash();
    if (id) showDrive(id);
  });

  const fromHash = driveFromHash();
  try {
    await selectDrive(fromHash ?? story.id, false);
    if (fromHash) $("drives").scrollIntoView();
  } catch (err) {
    showError(err);
  }
}

main();
