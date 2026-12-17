// CarPi progress page: fills the drive strips and the opening totals from ../data/all.json.
// The entries are plain HTML in index.html, so they read without this script. Pure functions are
// exported for tests/js/progress.test.mjs; main() runs only in a browser. Dates only, never a time.

export const GAP_DAYS = 7;   // this many days or more without drives: their own "no drives logged" line

const DAY_MS = 86400000;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const toTime = (day) => Date.parse(`${day}T00:00:00Z`);
export const addDays = (day, n) => new Date(toTime(day) + n * DAY_MS).toISOString().slice(0, 10);
export const daysBetween = (a, b) => Math.round((toTime(b) - toTime(a)) / DAY_MS);
export const fmtDay = (day) => `${MONTHS[Number(day.slice(5, 7)) - 1]} ${Number(day.slice(8, 10))}`;

export function fmtRange(from, to) {
  if (from === to) return fmtDay(from);
  if (from.slice(0, 7) === to.slice(0, 7)) return `${fmtDay(from)} – ${Number(to.slice(8, 10))}`;
  return `${fmtDay(from)} – ${fmtDay(to)}`;
}

const plural = (n, word) => `${n.toLocaleString("en-US")} ${word}${n === 1 ? "" : "s"}`;

export function lineText(line) {
  const what = line.gap ? "no drives logged"
    : `${plural(line.drives, "drive")} · ${Math.round(line.miles).toLocaleString("en-US")} mi`;
  return `${fmtRange(line.from, line.to)} · ${what}`;
}

// The entries' data-days strings ("2026-11-02 2026-11-03") -> {days, first, last}, newest first
export function entriesFrom(dataDays) {
  return dataDays
    .map((s) => s.trim().split(/\s+/).filter(Boolean).sort())
    .filter((days) => days.length)
    .map((days) => ({ days, first: days[0], last: days[days.length - 1] }))
    .sort((a, b) => (a.first < b.first ? 1 : -1));
}

// Drives and miles on [from, to], both days included, from the build's [[day, drives, miles], ...]
function sum(perDay, from, to) {
  let drives = 0, miles = 0;
  for (const [day, n, mi] of perDay) {
    if (day >= from && day <= to) { drives += n; miles += mi; }
  }
  return { drives, miles: Math.round(miles * 10) / 10 };
}

export const ownDrives = (perDay, entry) => sum(perDay, entry.first, entry.last);

// The days in [from, to] that had drives, as one line from the first to the last of them, with a
// bar per day in between (0 for a day without drives). null if no day had drives.
function driveLine(from, to, byDay) {
  const busy = [];
  for (let d = from; d <= to; d = addDays(d, 1)) if (byDay.has(d)) busy.push(d);
  if (!busy.length) return null;
  const first = busy[0], last = busy[busy.length - 1];
  const bars = [];
  for (let d = first; d <= last; d = addDays(d, 1)) bars.push({ day: d, miles: byDay.get(d)?.[1] ?? 0 });
  let drives = 0, miles = 0;
  for (const d of busy) { drives += byDay.get(d)[0]; miles += byDay.get(d)[1]; }
  return { gap: false, from: first, to: last, drives, miles, bars };
}

// The days strictly between `after` and `before`, as lines, newest first. A run of GAP_DAYS or more
// days without drives is its own {gap: true} line; the drives around it make drive lines that span
// their first to last day with drives. A stretch with no drives that is shorter than that gives [].
export function stretch(perDay, after, before) {
  const from = addDays(after, 1), to = addDays(before, -1);
  if (from > to) return [];
  const byDay = new Map(perDay.filter(([d, n]) => d >= from && d <= to && n > 0).map(([d, n, mi]) => [d, [n, mi]]));
  const lines = [];
  let segment = from, quiet = null;
  for (let d = from; d <= addDays(to, 1); d = addDays(d, 1)) {   // one day past the end closes a quiet run
    if (d <= to && !byDay.has(d)) { quiet ??= d; continue; }
    if (quiet !== null && daysBetween(quiet, d) >= GAP_DAYS) {
      const earlier = driveLine(segment, addDays(quiet, -1), byDay);
      if (earlier) lines.push(earlier);
      lines.push({ gap: true, from: quiet, to: addDays(d, -1) });
      segment = d;
    }
    quiet = null;
  }
  const last = driveLine(segment, to, byDay);
  if (last) lines.push(last);
  return lines.reverse();
}

// Drives after the newest entry, up to the latest drive
export function sinceThen(perDay, entries, latest) {
  if (!entries.length || !latest || latest <= entries[0].last) return [];
  return stretch(perDay, entries[0].last, addDays(latest, 1));
}

export function totals(entries, story, today) {
  const work = [...new Set(entries.flatMap((e) => e.days))].sort();
  return {
    days: work.length ? daysBetween(work[0], today) + 1 : 0,
    workDays: work.length,
    drives: story?.totals?.drives ?? null,
    miles: story?.totals?.miles ?? null,
    tests: story?.project?.tests ?? null,
  };
}

// ---------- In the browser ----------

const localDay = (d) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function setTotal(id, value) {
  const dd = document.getElementById(id);
  if (!dd || value == null) return;
  const text = Math.round(value).toLocaleString("en-US");
  dd.textContent = text;
  dd.dataset.value = text;            // site.js counts up to this when shifting into Sport
}

function strip(lines, maxMiles, label) {
  const box = el("div", "strip");
  if (label) box.append(el("p", "strip-label", label));
  for (const line of lines) {
    const row = el("p", line.gap ? "strip-line is-gap" : "strip-line");
    if (!line.gap) {
      const bars = el("span", "bars");
      bars.setAttribute("aria-hidden", "true");
      for (const b of line.bars) {
        const bar = el("i");
        bar.style.height = `${b.miles > 0 ? Math.max(8, Math.round((100 * b.miles) / maxMiles)) : 0}%`;
        bar.title = `${fmtDay(b.day)} · ${Math.round(b.miles)} mi`;
        bars.append(bar);
      }
      row.append(bars);
    }
    row.append(el("span", "strip-text", lineText(line)));
    box.append(row);
  }
  return box;
}

async function main() {
  const articles = [...document.querySelectorAll("article.entry[data-days]")];
  const entries = entriesFrom(articles.map((a) => a.dataset.days));
  let story = null;
  try {
    const reply = await fetch("../data/all.json");
    if (reply.ok) story = await reply.json();
  } catch (error) { /* offline or not built: the entries still read */ }

  const t = totals(entries, story, localDay(new Date()));
  setTotal("total-days", t.days);
  setTotal("total-work", t.workDays);
  setTotal("total-drives", t.drives);
  setTotal("total-miles", t.miles);
  setTotal("total-tests", t.tests);

  const perDay = Array.isArray(story?.days) ? story.days : null;
  if (!perDay || !entries.length) return;
  const maxMiles = Math.max(1, ...perDay.map((d) => d[2]));
  entries.forEach((entry, i) => {
    const article = document.getElementById(entry.first);
    if (!article) return;
    const own = ownDrives(perDay, entry);
    const slot = article.querySelector(".drives");
    if (own.drives && slot) slot.textContent = plural(own.drives, "drive");
    const older = entries[i + 1];
    const lines = older ? stretch(perDay, older.last, entry.first) : [];
    if (lines.length) article.after(strip(lines, maxMiles));
  });
  const since = sinceThen(perDay, entries, story.totals?.latest);
  if (since.length) document.getElementById(entries[0].first)?.before(strip(since, maxMiles, "Since then"));
}

if (typeof document !== "undefined") main();
