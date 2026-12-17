#!/usr/bin/env python3
"""
probe_rate.py - one-time check: how fast can rows go with the engine running?

With up to six values per request the logger reads about 11 rows a second with the engine running
(20, its cap, with the engine off). Two things set the pace besides the engine's reply time:

  - The gap. A long reply comes in several CAN frames, and the logger's flow-control frame tells
    the engine how long to wait between them (FC_SEPARATION_MS, 5 ms). Each row's two six-value
    replies come in 4-5 frames, so 5 ms costs about 25 ms of a ~90 ms row. A shorter gap is faster,
    but the Pi's CAN chip (MCP2515) holds only two frames: frames that arrive too fast can be lost.
  - Packing. A row's 12 every-row values fill two requests; the slow value or two due on it make a
    third. Reading the slow values six at a time on every 4th row instead takes about 2.25 requests
    a row.

What it sends to the car, and nothing else (standard OBD-II Mode 01, read-only):
  01 00 / 20 / 40 / 60    which values the engine supports
  01 xx                    each default value once alone (to learn its reply length), and 01 0C
                           ROUNDS times alone (one request's time)
  01 xx ... (up to 6)      a default row ROUNDS times at each gap (5, 2, 1, 0 ms), then the slow
                           values six at a time
For each gap it counts incomplete rows and the CAN chip's dropped-frame counters (rx_over_errors,
rx_fifo_errors, rx_dropped in /sys/class/net/can0/statistics). It sends nothing until it hears the
car's gateway, and puts the gap back afterwards.

Run it in an SSH session on the Pi, parked with the ENGINE RUNNING, the logger stopped:
    sudo systemctl stop carpi-logger
    python3 ~/carpi/probe_rate.py
    sudo systemctl start carpi-logger
It takes about 20 seconds and saves ~/carpi/probes/rate-<time>.json.
"""
import argparse
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

import can

import carpi_logger as cl
import carpi_presets
from probe_multipid import bus_awake
from probe_oil import logger_running

GAPS_MS = (5, 2, 1, 0)
ROUNDS = 40
SLOW_EVERY = 4               # packed: the slow values six at a time on every 4th row
COUNTERS = ("rx_over_errors", "rx_fifo_errors", "rx_dropped")
STATS = Path("/sys/class/net/can0/statistics")


def can_counters(stats=STATS):
    """The CAN chip's dropped-frame counters, or None where there are none (a PC)."""
    out = {}
    for name in COUNTERS:
        try:
            out[name] = int((stats / name).read_text())
        except (OSError, ValueError):
            return None
    return out


def _dropped(before, after):
    if before is None or after is None:
        return None
    return sum(after.get(k, 0) - before.get(k, 0) for k in after)


def _ms(times):
    return round(statistics.median(times) * 1000, 1)


def check(engine, rounds=ROUNDS, gaps=GAPS_MS, counters=can_counters):
    """Everything the probe measures, as one JSON-ready dict (see the module docstring)."""
    weights = carpi_presets.DEFAULT["weights"]
    top = max(weights.values())
    supported = engine.supported()
    pids = [int(p, 16) for p in weights if int(p, 16) in supported]
    reader = cl.RowReader(engine, pids)                       # learns the reply lengths
    lengths = reader.lengths
    fast = [p for p in pids if weights[f"{p:02X}"] == top and p in lengths]
    slow = [p for p in pids if weights[f"{p:02X}"] < top and p in lengths]
    rpm = engine.request(0x0C)
    single = []
    for _ in range(rounds):
        t = time.perf_counter()
        engine.request(0x0C)
        single.append(time.perf_counter() - t)

    groups = [fast[i:i + cl.MAX_PER_REQUEST] for i in range(0, len(fast), cl.MAX_PER_REQUEST)]
    results, saved = {}, engine.separation
    try:
        for gap in gaps:
            engine.separation = gap
            before, rows, complete = counters(), [], 0
            for k in range(rounds):                           # a default row: 2 batches + 1 slow alone
                t, ok = time.perf_counter(), True
                for g in groups:
                    ok &= len(g) < 2 or engine.request_many(g, lengths) is not None
                if slow:
                    ok &= engine.request(slow[k % len(slow)]) is not None
                rows.append(time.perf_counter() - t)
                complete += ok
            row_s = statistics.median(rows)
            results[str(gap)] = {"rounds": rounds, "complete": complete, "ms_per_row": _ms(rows),
                                 "rows_per_s": round(1 / row_s, 1) if row_s else None,
                                 "overruns": _dropped(before, counters())}
        clean = [g for g in gaps if results[str(g)]["complete"] == rounds and not results[str(g)]["overruns"]]
        best = min(clean) if clean else None
        packed = None
        if best is not None:
            engine.separation = best
            fast_rows, slow_batches = [], []
            for k in range(rounds):
                t = time.perf_counter()
                for g in groups:
                    if len(g) > 1:
                        engine.request_many(g, lengths)
                fast_rows.append(time.perf_counter() - t)
                batch = slow[(k * cl.MAX_PER_REQUEST) % max(len(slow), 1):][:cl.MAX_PER_REQUEST]
                if len(batch) > 1:
                    t = time.perf_counter()
                    engine.request_many(batch, lengths)
                    slow_batches.append(time.perf_counter() - t)
            row_s = statistics.median(fast_rows) + (statistics.median(slow_batches) if slow_batches else 0) / SLOW_EVERY
            packed = {"gap_ms": best, "ms_per_row": round(row_s * 1000, 1), "rows_per_s": round(1 / row_s, 1) if row_s else None}
    finally:
        engine.separation = saved
    return {"rpm": cl.PIDS[0x0C][0][1](rpm) if rpm else None, "single_ms": _ms(single),
            "fast": [f"{p:02X}" for p in fast], "slow": [f"{p:02X}" for p in slow],
            "gaps": results, "best_gap_ms": best, "packed": packed, "verdict": verdict(results, best, packed)}


def verdict(gaps, best, packed):
    if best is None:
        return "no gap was clean (incomplete rows or dropped frames): keep 5 ms"
    now = gaps[str(cl.FC_SEPARATION_MS)]["rows_per_s"] if str(cl.FC_SEPARATION_MS) in gaps else None
    line = f"gap {best} ms is clean: {gaps[str(best)]['rows_per_s']} rows/s (now {now})"
    if packed:
        line += f"; with the slow values packed six at a time, about {packed['rows_per_s']} rows/s"
    return line


def report(result):
    rpm = result["rpm"]
    print(f"Engine at {rpm:.0f} rpm{'' if rpm and rpm > 400 else '  <- not running: times will be optimistic'}"
          if rpm is not None else "Engine speed unknown")
    print(f"One value alone: {result['single_ms']} ms a request")
    print(f"{'gap':>6} {'ms/row':>8} {'rows/s':>7} {'complete':>9} {'dropped':>8}")
    for gap, g in result["gaps"].items():
        dropped = "-" if g["overruns"] is None else g["overruns"]
        print(f"{gap + ' ms':>6} {g['ms_per_row']:>8} {g['rows_per_s']:>7} {g['complete']:>4}/{g['rounds']:<4} {dropped:>8}")
    print(result["verdict"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="One-time check: how fast rows can go (read-only Mode 01).")
    ap.add_argument("--channel", default="can0")
    ap.add_argument("--interface", default="socketcan")
    ap.add_argument("--rounds", type=int, default=ROUNDS)
    ap.add_argument("--outdir", default="~/carpi/probes")
    args = ap.parse_args(argv)

    if logger_running():
        sys.exit("carpi-logger is running. Stop it first, so only one program talks to the car:\n"
                 "  sudo systemctl stop carpi-logger")
    try:
        bus = can.Bus(interface=args.interface, channel=args.channel,
                      can_filters=[dict(can_id=cl.ENGINE_RX, can_mask=0x7FF, extended=False),
                                   dict(can_id=cl.KEEPALIVE_ID, can_mask=0x1FFFFFFF, extended=True)])
    except (OSError, can.CanError) as e:
        sys.exit(f"Can't open {args.channel}: {e}\nCheck: ip link show {args.channel}")
    try:
        if not bus_awake(bus):
            sys.exit("Nothing on the bus: the car seems to be asleep. Start the engine and try again. Nothing was sent.")
        engine = cl.Engine(bus)
        if not engine.detect():
            sys.exit("The engine didn't answer 01 00. Is the engine running?")
        result = check(engine, rounds=args.rounds)
    finally:
        bus.shutdown()
    report(result)
    outdir = Path(args.outdir).expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / f"rate-{datetime.now():%Y-%m-%d_%H%M%S}.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Saved {path}")


if __name__ == "__main__":
    main()
