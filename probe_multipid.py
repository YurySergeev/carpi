#!/usr/bin/env python3
"""
probe_multipid.py - one-time check: does this engine answer several OBD-II values in one request?

CarPi asks for one value per request today: about 100 requests a second at ~10 ms each, about 7.6
rows a second. OBD-II on CAN (SAE J1979) lets one request name up to six PIDs, answered in one
reply. If this engine does that, the logger can read the same values in far fewer requests.

What it sends to the car, and nothing else (standard OBD-II Mode 01, read-only, like any scan tool):
  01 00 / 20 / 40 / 60   which values the engine supports
  01 xx                   each value CarPi logs, alone, to learn how long its answer is
  01 xx xx ... (2 to 6)   the default preset's every-row values, several per request, ROUNDS times
                          for each request size, timed and checked against what came back
  01 xx xx ... (6)        six slow-changing values, compared with the same values read alone
It sends nothing until it hears the car's gateway on the bus (it never wakes a sleeping car).

Run it in an SSH session on the Pi, parked with the engine running, the logger stopped:
    sudo systemctl stop carpi-logger
    python3 ~/carpi/probe_multipid.py
    sudo systemctl start carpi-logger
It takes about 15 seconds and saves ~/carpi/probes/multipid-<time>.json.
"""
import argparse
import json
import statistics
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import can

import carpi_logger as cl
import carpi_presets
from probe_oil import logger_running

MAX_PER_REQUEST = 6            # SAE J1979: a Mode 01 request on CAN names at most six PIDs
SIZES = (1, 2, 3, 4, 6)
ROUNDS = 20
AWAKE_WAIT_S = 3.0             # the gateway's keep-alive comes about twice a second
FAST = [int(p, 16) for p, w in carpi_presets.DEFAULT["weights"].items()
        if w == max(carpi_presets.DEFAULT["weights"].values())]       # the 12 every-row values
STEADY = [0x05, 0x0F, 0x33, 0x46, 0x2F, 0x42]  # coolant, intake, baro, outside, fuel, volts: slow to change
TOLERANCE = {0x05: 1, 0x0F: 2, 0x33: 1, 0x46: 1, 0x2F: 2, 0x42: 0.3}


def bus_awake(bus, wait=AWAKE_WAIT_S):
    """True once any frame arrives within `wait` seconds (the gateway's keep-alive); sends nothing."""
    deadline = time.monotonic() + wait
    while (left := deadline - time.monotonic()) > 0:
        if bus.recv(left) is not None:
            return True
    return False


def chunks(pids, k):
    """pids in requests of at most k (k <= MAX_PER_REQUEST)."""
    if not 1 <= k <= MAX_PER_REQUEST:
        raise ValueError(f"1 to {MAX_PER_REQUEST} values per request, not {k}")
    return [pids[i:i + k] for i in range(0, len(pids), k)]


def parse_many(payload, lengths):
    """A Mode 01 reply (41 pid data pid data ...) -> {pid: data bytes}. ValueError if it isn't one,
    names a PID with no known length, or is cut short."""
    if not payload or payload[0] != 0x41:
        raise ValueError("not a Mode 01 reply")
    out, i = {}, 1
    while i < len(payload):
        pid = payload[i]
        if pid not in lengths:
            raise ValueError(f"PID 0x{pid:02X} with no known length")
        n = lengths[pid]
        if i + 1 + n > len(payload):
            raise ValueError(f"PID 0x{pid:02X} cut short")
        out[pid] = bytes(payload[i + 1:i + 1 + n])
        i += 1 + n
    return out


def ask_many(engine, pids, lengths):
    """One request for up to six PIDs: ({pid: data}, None) when every one came back, else (partial or
    None, why)."""
    payload = engine._transact([0x01] + list(pids))
    if payload is None:
        return None, "no reply"
    if len(payload) >= 3 and payload[0] == 0x7F and payload[1] == 0x01:
        return None, f"refused 0x{payload[2]:02X}"
    try:
        got = parse_many(payload, lengths)
    except ValueError:
        return None, "unreadable"
    return got, None if set(got) == set(pids) else "incomplete"


def decode(pid, data):
    """The value's first column, as the logger decodes it (2 decimals)."""
    try:
        v = cl.PIDS[pid][0][1](data)
    except (IndexError, KeyError, ZeroDivisionError):
        return None
    return None if v is None else round(v, 2)


def check(engine, rounds=ROUNDS, sizes=SIZES):
    """Everything the probe measures, as one JSON-ready dict (see the module docstring)."""
    supported = engine.supported()
    lengths = {}
    for pid in sorted(p for p in (int(k, 16) for k in carpi_presets.CATALOG) if p in supported):
        data = engine.request(pid)
        if data is not None:
            lengths[pid] = len(data)
    fast = [p for p in FAST if p in lengths]
    results = {}
    for k in sizes:
        times, complete, errors, sample = [], 0, Counter(), None
        for _ in range(rounds):
            t0, ok = time.monotonic(), True
            for group in chunks(fast, k):
                if k == 1:
                    data = engine.request(group[0])
                    ok &= data is not None and len(data) == lengths[group[0]]
                    continue
                got, why = ask_many(engine, group, lengths)
                if why:
                    ok = False
                    errors[why] += 1
                elif sample is None:
                    sample = {f"{p:02X}": d.hex() for p, d in got.items()}
            times.append(time.monotonic() - t0)
            complete += ok
        results[str(k)] = {"requests_per_round": len(chunks(fast, k)), "rounds": rounds, "complete": complete,
                           "ms_per_round": round(statistics.median(times) * 1000, 1), "errors": dict(errors),
                           "sample": sample}
    steady = [p for p in STEADY if p in lengths]
    alone = {p: decode(p, engine.request(p) or b"") for p in steady}
    together, _ = ask_many(engine, steady, lengths) if len(steady) > 1 else (None, None)
    values = {}
    for p in steady:
        a, b = alone[p], decode(p, together[p]) if together and p in together else None
        values[f"{p:02X}"] = {"alone": a, "together": b,
                              "match": a is not None and b is not None and abs(a - b) <= TOLERANCE[p]}
    return {"supported": sorted(f"{p:02X}" for p in supported),
            "lengths": {f"{p:02X}": n for p, n in lengths.items()},
            "fast": [f"{p:02X}" for p in fast], "sizes": results, "values": values,
            "verdict": verdict(results, values)}


def verdict(results, values):
    best = max((k for k, r in results.items() if k != "1" and r["complete"] == r["rounds"] and r["rounds"]),
               key=int, default=None)
    if best is None or not all(v["match"] for v in values.values()):
        return "no: this engine doesn't answer several values per request reliably; keep one at a time"
    one, many = results["1"]["ms_per_round"], results[best]["ms_per_round"]
    return (f"yes: up to {best} values per request, every round complete; the every-row values take "
            f"{many:.0f} ms instead of {one:.0f} ms ({one / max(many, 0.1):.1f}x faster)")


def report(result):
    print(f"Every-row values: {' '.join(result['fast'])}")
    print(f"{'per request':>12} {'requests':>9} {'ms/round':>9} {'complete':>9}  errors")
    for k, r in result["sizes"].items():
        errs = ", ".join(f"{e} x{n}" for e, n in r["errors"].items()) or "-"
        print(f"{k:>12} {r['requests_per_round']:>9} {r['ms_per_round']:>9} {r['complete']:>4}/{r['rounds']:<4}  {errs}")
    for pid, v in result["values"].items():
        print(f"  01 {pid}: alone {v['alone']}, together {v['together']}{'' if v['match'] else '  <- differs'}")
    print(result["verdict"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="One-time check: several OBD-II values per request (read-only Mode 01).")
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
            sys.exit("Nothing on the bus: the car seems to be asleep. Turn the ignition on (engine running) "
                     "and try again. Nothing was sent.")
        engine = cl.Engine(bus)
        if not engine.detect():
            sys.exit("The engine didn't answer 01 00. Is the engine running?")
        result = check(engine, rounds=args.rounds)
    finally:
        bus.shutdown()
    report(result)
    outdir = Path(args.outdir).expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / f"multipid-{datetime.now():%Y-%m-%d_%H%M%S}.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Saved {path}")


if __name__ == "__main__":
    main()
