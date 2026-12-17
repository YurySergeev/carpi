// Tests for web/progress/progress.js (the progress page's drive strips and totals).
// Run: node --test "tests/js/*.test.mjs"   (Node's built-in runner; no packages)
import test from "node:test";
import assert from "node:assert/strict";
import { entriesFrom, stretch, sinceThen, ownDrives, totals, lineText, fmtRange } from "../../web/progress/progress.js";

// Real per-day numbers around Nov-Dec 2026: [day, drives, miles]
const DAYS = [["2026-11-02", 4, 68.2], ["2026-11-03", 6, 75.8], ["2026-11-04", 7, 53.0], ["2026-11-06", 8, 107.9],
  ["2026-11-07", 10, 35.4], ["2026-11-08", 3, 15.0], ["2026-12-16", 1, 58.0], ["2026-12-17", 4, 71.0]];
const ENTRIES = entriesFrom(["2026-12-17", "2026-12-16", "2026-12-15", "2026-11-02 2026-11-03"]);

test("entries come newest first, each with its span", () => {
  assert.deepEqual(entriesFrom(["2026-11-03 2026-11-02", "2026-12-15", " "]).map((e) => [e.first, e.last]),
    [["2026-12-15", "2026-12-15"], ["2026-11-02", "2026-11-03"]]);
});

test("a week or more without drives is its own line; lines run newest first", () => {
  const lines = stretch(DAYS, "2026-11-03", "2026-12-15");
  assert.deepEqual(lines.map(lineText), ["Nov 9 – Dec 14 · no drives logged", "Nov 4 – 8 · 28 drives · 211 mi"]);
  assert.deepEqual(lines[1].bars.map((b) => b.miles), [53.0, 0, 107.9, 35.4, 15.0]);   // Nov 4..8, oldest first
});

test("drives on an entry's own days go on its date line, not in a strip", () => {
  assert.deepEqual(stretch(DAYS, "2026-10-30", "2026-11-02"), []);
  assert.deepEqual(ownDrives(DAYS, ENTRIES[3]), { drives: 10, miles: 144 });
});

test("neighbouring working days get no strip", () => {
  assert.deepEqual(stretch(DAYS, "2026-12-15", "2026-12-16"), []);
});

test("a short stretch without drives shows nothing", () => {
  assert.deepEqual(stretch(DAYS, "2026-10-29", "2026-11-02"), []);      // Oct 30 - Nov 1: 3 quiet days
  assert.deepEqual(stretch([], "2026-10-24", "2026-10-30"), []);        // 5 quiet days
});

test("a drive line spans its first to last day with drives", () => {
  const lines = stretch([["2026-09-28", 7, 98.7], ["2026-10-01", 5, 78.4]], "2026-09-26", "2026-10-02");
  assert.deepEqual(lines.map(lineText), ["Sep 28 – Oct 1 · 12 drives · 177 mi"]);
});

test("since then: only when drives came after the newest entry", () => {
  assert.deepEqual(sinceThen(DAYS, ENTRIES, "2026-12-17"), []);
  const later = [...DAYS, ["2026-12-19", 2, 20.4]];
  assert.deepEqual(sinceThen(later, ENTRIES, "2026-12-19").map(lineText), ["Dec 19 · 2 drives · 20 mi"]);
  assert.deepEqual(sinceThen(later, [], "2026-12-19"), []);
});

test("totals count each working day once, and the first day itself", () => {
  const story = { totals: { drives: 92, miles: 1012.4 }, project: { tests: 640 } };
  assert.deepEqual(totals(entriesFrom(["2026-09-26", "2026-09-25 2026-09-26"]), story, "2026-09-27"),
    { days: 3, workDays: 2, drives: 92, miles: 1012.4, tests: 640 });
  assert.deepEqual(totals(entriesFrom(["2026-09-25"]), null, "2026-09-25"),
    { days: 1, workDays: 1, drives: null, miles: null, tests: null });
});

test("date ranges read like the page", () => {
  assert.equal(fmtRange("2026-10-31", "2026-10-31"), "Oct 31");
  assert.equal(fmtRange("2026-11-04", "2026-11-08"), "Nov 4 – 8");
  assert.equal(fmtRange("2026-09-28", "2026-10-01"), "Sep 28 – Oct 1");
});
