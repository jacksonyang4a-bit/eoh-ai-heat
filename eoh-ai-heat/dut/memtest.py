"""Memory speed test: why does the AI write more slowly at 2.0 GHz than at 1.9 GHz?

At every chip speed (shuffled, 5 repeats) it measures, without the AI:
  calc   pure calculation, no memory (should rise exactly with the clock)
  read   reading lots of memory with 3 cores, like the AI reading its weights
  RAM    waiting time for one random piece of memory
  L3     waiting time for the chip's shared cache

Close the dashboard tab first, then:   cd ~/eoh-ai-heat && python3 -m dut.memtest
Show the newest table again:           python3 -m dut.memtest --summary
Files: data/sweeps/MEM_<time>.json and MEM_<time>_summary.csv
"""
import argparse
import csv
import json
import random
import statistics as st
import subprocess
import tempfile
import time
from pathlib import Path

from .sweep import SWEEPS, call, log, only_one

TESTS = ("calc_ghz", "read_gbs", "ram_ns", "l3_ns")
# Writing time per token from sweep E2_20261226-151701, for comparison
AI_WRITE_MS = {1500: 95.75, 1600: 90.03, 1700: 85.66, 1800: 82.04, 1900: 79.25,
               2000: 84.45, 2100: 81.35, 2200: 78.67, 2300: 76.46, 2400: 74.64}


def build(folder):
    exe = Path(folder) / "memtest"
    src = Path(__file__).with_name("memtest.c")
    subprocess.run(["gcc", "-O3", "-mcpu=native", "-pthread", str(src), "-o", str(exe)], check=True)
    return exe


def core_clock_mhz():
    """Clock of the rest of the chip (not the CPU cores), or None."""
    try:
        out = subprocess.run(["vcgencmd", "measure_clock", "core"], capture_output=True, text=True).stdout
        return round(int(out.strip().split("=")[1]) / 1e6)
    except (OSError, IndexError, ValueError):
        return None


def measure(exe, khz, seconds):
    """One set of tests at one speed. Returns a dict; 'problem' says why it can't be trusted."""
    if call("/status")["busy"]:
        return {"problem": "the AI is busy (is the dashboard running a question?)"}
    call("/idle", {"freq_khz": khz})
    out = subprocess.run([str(exe), str(seconds)], check=True, capture_output=True, text=True).stdout
    r = dict(zip(TESTS, map(float, out.split())))
    r["core_clock_mhz"] = core_clock_mhz()
    s = call("/status")
    r.update(temp_c=s["temp_c"], throttled=s["throttled"], problem=None)
    if s["busy"] or abs(s["freq_khz"] / khz - 1) > 0.01:
        r["problem"] = "the AI or another program changed the chip speed"
    elif int(s["throttled"], 16) & 0xF:
        r["problem"] = f"the Pi was slowing itself down ({s['throttled']})"
    elif abs(r["calc_ghz"] / (khz / 1e6) - 1) > 0.03:
        r["problem"] = f"the chip really ran at {r['calc_ghz']:.2f} GHz"
    return r


def summarize(data, path):
    by = {}
    for r in data["runs"]:
        if not r["problem"]:
            by.setdefault(r["freq_khz"] // 1000, []).append(r)
    rows = []
    for mhz in sorted(by):
        row = {"freq_mhz": mhz, "n": len(by[mhz])}
        for t in TESTS:
            v = [r[t] for r in by[mhz]]
            row[t] = st.mean(v)
            row[t + "_sd"] = st.stdev(v) if len(v) > 1 else 0.0
        row["core_clock_mhz"] = by[mhz][0]["core_clock_mhz"]
        row["ai_write_ms_E2"] = AI_WRITE_MS.get(mhz)
        rows.append(row)
    if not rows:
        print("No usable measurements.")
        return rows
    print("\n   MHz  n   calc GHz    read GB/s        RAM wait ns      L3 wait ns     AI writing ms/token (E2)")
    for r in rows:
        ai = f"{r['ai_write_ms_E2']:.1f}" if r["ai_write_ms_E2"] else "-"
        print(f"  {r['freq_mhz']}  {r['n']}    {r['calc_ghz']:.3f}   {r['read_gbs']:6.2f} ± {r['read_gbs_sd']:.2f}   "
              f"{r['ram_ns']:6.1f} ± {r['ram_ns_sd']:.1f}   {r['l3_ns']:5.2f} ± {r['l3_ns_sd']:.2f}      {ai}")
    d = {r["freq_mhz"]: r for r in rows}
    if 1900 in d and 2000 in d:
        a, b = d[1900], d[2000]
        print("\nGoing from 1900 to 2000 MHz (the clock itself rises 5.3%):")
        for name, t in (("calculation speed", "calc_ghz"), ("memory reading speed", "read_gbs"),
                        ("RAM waiting time", "ram_ns"), ("L3 waiting time", "l3_ns")):
            print(f"  {name:21s} {(b[t] / a[t] - 1) * 100:+5.1f}%")
        print(f"  {'AI writing speed (E2)':21s} {(AI_WRITE_MS[1900] / AI_WRITE_MS[2000] - 1) * 100:+5.1f}%")
    out = path.with_name(path.stem + "_summary.csv")
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, rows[0].keys())
        w.writeheader()
        w.writerows(rows)
    print("\nsaved:", out)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--seconds", type=float, default=1.0, help="length of each of the 4 tests")
    ap.add_argument("--freqs", default="", help="kHz, separated by commas; default is every speed")
    ap.add_argument("--summary", action="store_true", help="only print the newest table")
    a = ap.parse_args()
    if a.summary:
        found = sorted(p for p in SWEEPS.glob("MEM_*.json"))
        if not found:
            raise SystemExit("No memory test has been run yet.")
        summarize(json.loads(found[-1].read_text()), found[-1])
        return
    SWEEPS.mkdir(parents=True, exist_ok=True)
    lock = only_one()        # keep the variable: closing the file would release the lock
    freqs = [int(x) for x in a.freqs.split(",")] if a.freqs else call("/freqs")
    order = [f for f in freqs for _ in range(a.repeats)]
    random.Random(1).shuffle(order)
    path = SWEEPS / f"MEM_{time.strftime('%Y%m%d-%H%M%S')}.json"
    data = {"id": path.stem, "seconds": a.seconds, "runs": []}
    before = call("/status")["freq_khz"]
    with tempfile.TemporaryDirectory() as tmp:
        exe = build(tmp)
        t0 = time.time()
        try:
            for k, khz in enumerate(order, 1):
                for attempt in range(3):
                    r = {"freq_khz": khz, **measure(exe, khz, a.seconds)}
                    data["runs"].append(r)
                    path.write_text(json.dumps(data, indent=1))
                    if not r["problem"]:
                        break
                    log(f"{khz // 1000} MHz: {r['problem']}; trying again in 20 s")
                    time.sleep(20)
                if not r["problem"]:
                    left = (time.time() - t0) / k * (len(order) - k) / 60
                    log(f"[{k}/{len(order)}] {khz // 1000} MHz  read {r['read_gbs']:.2f} GB/s  RAM {r['ram_ns']:.0f} ns  "
                        f"{r['temp_c']:.0f} °C  (about {left:.0f} min left)")
        finally:
            if before in freqs and not call("/status")["busy"]:
                call("/idle", {"freq_khz": before})
    summarize(data, path)
    del lock


if __name__ == "__main__":
    main()
