"""Phase 5: calibrate the Pi's own power reading against the FNB58 USB meter.

The FNB58 sits on the USB-C power cable, so it sees everything the board takes in.
The Pi's PMIC only sees its internal rails. This script holds the Pi at several steady
loads, asks you to type what the FNB58 shows, and fits:

    FNB58 watts  =  a * (PMIC all-rails watts)  +  b

Run (llama-server must be running, the dashboard must be idle):
    cd ~/eoh-ai-heat && sudo python3 -m dut.calibrate --mode energy     (recommended)
    cd ~/eoh-ai-heat && sudo python3 -m dut.calibrate --mode watts      (read the W number by eye)
"energy" mode: you read the FNB58's accumulated Wh at the start and end of a timed window;
average watts = (Wh_end - Wh_start) * 3600 / window seconds. Immune to the W number jumping around.
Options: --window 60 --settle 15 --freqs 1500000,1900000,2400000
Results: data/calib/calib_<time>.csv and data/calib/calib.json (the latest fit)
"""
import argparse
import csv
import json
import subprocess
import threading
import time
from pathlib import Path

from . import freq_ctl, llm_client
from .sampler import Sampler

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "calib"

LOADS = [  # (name, kind)
    ("idle", "idle"),
    ("1 core busy", "stress1"),
    ("3 cores busy", "stress3"),
    ("AI writing answers", "ai"),
]


def start_load(kind):
    """Start a steady load. Returns a function that stops it."""
    if kind == "idle":
        return lambda: None
    if kind in ("stress1", "stress3"):
        cores, n = ("1", "1") if kind == "stress1" else ("1-3", "3")
        p = subprocess.Popen(["taskset", "-c", cores, "stress-ng", "--cpu", n,
                              "--cpu-method", "matrixprod", "--timeout", "300s", "--quiet"])
        def stop():
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        return stop
    if kind == "ai":
        stop_evt = threading.Event()
        def loop():
            while not stop_evt.is_set():
                try:
                    llm_client.ask("What is a heat sink? Answer in two short sentences, plain text.",
                                   n_predict=64)
                except Exception as e:
                    print("  (AI request failed:", e, ")")
                    time.sleep(1)
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        def stop():
            stop_evt.set()
            t.join(timeout=30)
        return stop
    raise ValueError(kind)


def ask_float(prompt, allow_blank=False):
    while True:
        s = input(prompt).strip().replace(",", ".")
        if allow_blank and s == "":
            return None
        try:
            return float(s)
        except ValueError:
            print("  Please type a number, like 6.42")


def fit(xs, ys):
    """Least-squares line y = a*x + b. Returns a, b, r2, max |residual|."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    a = sxy / sxx if sxx else 0.0
    b = my - a * mx
    res = [y - (a * x + b) for x, y in zip(xs, ys)]
    ss_tot = sum((y - my) ** 2 for y in ys)
    r2 = 1 - sum(r * r for r in res) / ss_tot if ss_tot else 0.0
    return a, b, r2, max(abs(r) for r in res)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["energy", "watts"], default="energy")
    ap.add_argument("--window", type=float, default=60, help="energy mode: seconds between the two Wh readings")
    ap.add_argument("--hold", type=float, default=40, help="watts mode: seconds per step")
    ap.add_argument("--settle", type=float, default=15, help="seconds before averaging starts")
    ap.add_argument("--freqs", default="1500000,1900000,2400000")
    a = ap.parse_args()
    freqs = [int(f) for f in a.freqs.split(",")]

    print("\nCalibration: Pi power reading vs FNB58")
    if a.mode == "energy":
        print(f"Each step: {int(a.settle)} s to settle, then a {int(a.window)} s window.")
        print("At each 'NOW', note the FNB58's Wh (energy) number. A phone photo is easiest.")
        print("You type both Wh numbers when the step ends.\n")
    else:
        print("Each step holds a steady load for", int(a.hold), "s.")
        print("When it says READ THE METER, watch the FNB58's W (watts) number for a few")
        print("seconds and remember a typical value. You type it in when the step ends.\n")
    room = ask_float("Room temperature in °C (press Enter to skip): ", allow_blank=True)

    OUT.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    rows = []
    total_steps = len(freqs) * len(LOADS)
    step = 0
    for f in freqs:
        mhz = freq_ctl.set_freq(f) / 1e6
        for name, kind in LOADS:
            step += 1
            print(f"\nStep {step}/{total_steps}: {mhz:.0f} MHz, {name}")
            stop_load = start_load(kind)
            s = Sampler(50)
            s.start()
            if a.mode == "energy":
                time.sleep(max(0.0, a.settle - 3))
                for c in (3, 2, 1):
                    print(f"  {c}…", flush=True); time.sleep(1)
                t_start = time.monotonic_ns()
                print("  >>> NOW: note the Wh (start) <<<", flush=True)
                end_at = t_start + int(a.window * 1e9)
                last_msg = 0
                while time.monotonic_ns() < end_at - 3_000_000_000:
                    left = int((end_at - time.monotonic_ns()) / 1e9)
                    if left // 15 != last_msg and left > 5:
                        last_msg = left // 15
                        print(f"  … {left} s left", flush=True)
                    time.sleep(0.2)
                for c in (3, 2, 1):
                    while time.monotonic_ns() < end_at - c * 1_000_000_000:
                        time.sleep(0.02)
                    print(f"  {c}…", flush=True)
                while time.monotonic_ns() < end_at:
                    time.sleep(0.005)
                t_end = time.monotonic_ns()
                print("  >>> NOW: note the Wh (end) <<<", flush=True)
                data = s.stop()
                stop_load()
                win = [r for r in data if t_start <= r[0] <= t_end]
            else:
                t0 = time.monotonic()
                told = False
                while (el := time.monotonic() - t0) < a.hold:
                    if el >= a.settle and not told:
                        print("  >>> READ THE METER NOW <<<")
                        told = True
                    time.sleep(0.2)
                data = s.stop()
                stop_load()
                t_cut = data[0][0] + a.settle * 1e9
                win = [r for r in data if r[0] >= t_cut]
                t_start, t_end = win[0][0], win[-1][0]
            # time-weighted average (energy / time), same idea as the meter's Wh counter
            def tavg(col):
                pts = [(r[0], r[col]) for r in win if r[col] is not None]
                e = sum((b[0] - a_[0]) / 1e9 * (a_[1] + b[1]) / 2 for a_, b in zip(pts, pts[1:]))
                return e / ((pts[-1][0] - pts[0][0]) / 1e9)
            pmic = tavg(4)
            core = tavg(3)
            temp = sum(r[5] for r in win) / len(win)
            # live throttle bits during the window: 0x1 under-voltage, 0x2 freq capped, 0x4 throttled, 0x8 soft temp limit
            live = 0
            for r in win:
                if r[8]:
                    live |= int(r[8], 16) & 0xF
            if a.mode == "energy":
                while True:
                    wh0 = ask_float("  FNB58 Wh at start: ")
                    wh1 = ask_float("  FNB58 Wh at end:   ")
                    if wh1 > wh0:
                        break
                    print("  The end value must be bigger than the start value. Try again.")
                window_s = (t_end - t_start) / 1e9
                meter = (wh1 - wh0) * 3600 / window_s
                print(f"  -> meter average: {meter:.3f} W over {window_s:.1f} s")
            else:
                meter = ask_float("  FNB58 watts: ")
            if live:
                print(f"  !!! WARNING: throttle flags {hex(live)} during this step"
                      f"{' (UNDER-VOLTAGE)' if live & 0x1 else ''}. This step is left out of the fit.")
            print(f"  Pi reading: {pmic:.2f} W all rails, {core:.2f} W core, {temp:.1f} °C"
                  f"  ->  meter minus Pi = {meter - pmic:+.2f} W")
            rows.append({"mode": a.mode, "freq_khz": f, "load": name, "fnb58_w": round(meter, 4), "pmic_total_w": round(pmic, 4),
                         "pmic_core_w": round(core, 4), "temp_c": round(temp, 2),
                         "samples": len(win), "room_c": room if room is not None else "",
                         "throttle_live": hex(live), "used": not live})
            time.sleep(3)  # let the load die down before the next step

    path = OUT / f"calib_{stamp}.csv"
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    good = [r for r in rows if r["used"]]
    if len(good) < 3:
        print("\nToo few clean steps to fit (throttling/under-voltage). Fix the power cable and rerun.")
        return
    xs = [r["pmic_total_w"] for r in good]
    ys = [r["fnb58_w"] for r in good]
    sl, ic, r2, worst = fit(xs, ys)
    ratio = sum(ys) / sum(xs)
    result = {"when": stamp, "a": sl, "b": ic, "r2": r2, "max_residual_w": worst,
              "mean_ratio": ratio, "n": len(good), "n_dropped": len(rows) - len(good), "room_c": room, "csv": path.name,
              "meaning": "FNB58_W = a * PMIC_all_rails_W + b"}
    with open(OUT / "calib.json", "w") as fh:
        json.dump(result, fh, indent=2)

    import os
    if os.geteuid() == 0:
        uid, gid = int(os.environ.get("SUDO_UID", 0)), int(os.environ.get("SUDO_GID", 0))
        for p in (OUT.parent, OUT, path, OUT / "calib.json"):
            os.chown(p, uid, gid)

    print("\n================ RESULT ================")
    print(f"FNB58 = {sl:.3f} x Pi reading {ic:+.3f} W")
    print(f"fit quality R² = {r2:.4f}, worst point off by {worst:.2f} W")
    print(f"on average the meter reads {ratio:.2f}x the Pi")
    print(f"saved: {path}")
    print("========================================")
    print("\n  load                    MHz   meter    Pi   diff")
    for r in rows:
        print(f"  {r['load']:<22} {r['freq_khz'] // 1000:>5}  {r['fnb58_w']:>5.2f}  {r['pmic_total_w']:>5.2f}"
              f"  {r['fnb58_w'] - r['pmic_total_w']:+.2f}{'' if r['used'] else '  (left out: ' + r['throttle_live'] + ')'}")


if __name__ == "__main__":
    main()
