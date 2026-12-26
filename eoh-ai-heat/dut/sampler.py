"""Power / temperature / frequency sampler.

Runs in its own process pinned to CPU core 0 (the AI uses cores 1-3).
Keeps every sample in memory and only hands the data back when stopped,
so it never writes to the SD card during a measurement.

Each sample row:
  t_ns        time.monotonic_ns() (steady clock, unaffected by time zones)
  core_v      VDD_CORE voltage (V)
  core_a      VDD_CORE current (A)
  core_w      core_v * core_a (W)
  total_w     sum of V*A over every PMIC rail that has both (W)
  temp_c      chip temperature (C), from sysfs
  freq_khz    Linux's current CPU frequency (kHz), from sysfs
  arm_hz      firmware-measured clock (Hz), every ~0.2 s, else blank
  throttled   vcgencmd get_throttled value, every ~1 s, else blank

Optionally it also publishes the latest values (and running energy totals)
into a small shared array, so the dashboard can show them live.

Test:  python3 -m dut.sampler --seconds 5
"""
import argparse
import multiprocessing as mp
import os
import re
import subprocess
import time

HEADER = ["t_ns", "core_v", "core_a", "core_w", "total_w",
          "temp_c", "freq_khz", "arm_hz", "throttled"]

# Shared "live" array layout (all floats)
LIVE_FIELDS = ["t_ns", "core_w", "total_w", "temp_c", "freq_khz", "e_core_j", "e_total_j"]

# Matches lines like "  VDD_CORE_A current(7)=3.79525000A"
RAIL_RE = re.compile(r"(\w+)_([AV])\s+(?:current|volt)\(\d+\)=([\d.]+)")

TEMP_PATH = "/sys/class/thermal/thermal_zone0/temp"
FREQ_PATH = "/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq"


def new_live():
    return mp.Array("d", len(LIVE_FIELDS))


def _vcgencmd(*args):
    return subprocess.run(["vcgencmd", *args], capture_output=True, text=True).stdout


def read_pmic():
    """One vcgencmd call that returns every rail. Returns (core_v, core_a, total_w)."""
    rails = {}
    for name, kind, val in RAIL_RE.findall(_vcgencmd("pmic_read_adc")):
        rails.setdefault(name, {})[kind] = float(val)
    core = rails.get("VDD_CORE", {})
    total = sum(r["A"] * r["V"] for r in rails.values() if "A" in r and "V" in r)
    return core.get("V"), core.get("A"), total


def read_temp():
    with open(TEMP_PATH) as f:
        return int(f.read()) / 1000.0


def read_freq_khz():
    with open(FREQ_PATH) as f:
        return int(f.read())


def read_now():
    """One reading, for the dashboard when no run is going."""
    cv, ca, tw = read_pmic()
    return {"core_w": cv * ca if cv is not None and ca is not None else None,
            "total_w": tw, "temp_c": read_temp(), "freq_khz": read_freq_khz()}


def _worker(stop_evt, out_q, rate_hz, live):
    try:
        os.sched_setaffinity(0, {0})
    except OSError:
        pass
    period_ns = int(1e9 / rate_hz)
    next_arm = next_thr = 0
    rows = []
    e_core = e_tot = 0.0
    prev = None
    if live is not None:
        with live.get_lock():
            for i in range(len(LIVE_FIELDS)):
                live[i] = 0.0
    t_next = time.monotonic_ns()
    while not stop_evt.is_set():
        t = time.monotonic_ns()
        cv, ca, tw = read_pmic()
        temp = read_temp()
        fk = read_freq_khz()
        arm = thr = ""
        if t >= next_arm:
            arm = _vcgencmd("measure_clock", "arm").strip().split("=")[-1]
            next_arm = t + 200_000_000
        if t >= next_thr:
            thr = _vcgencmd("get_throttled").strip().split("=")[-1]
            next_thr = t + 1_000_000_000
        cw = cv * ca if cv is not None and ca is not None else None
        rows.append((t, cv, ca, cw, tw, temp, fk, arm, thr))
        if live is not None:
            if prev is not None:
                dt = (t - prev[0]) / 1e9
                if cw is not None and prev[1] is not None:
                    e_core += dt * (cw + prev[1]) / 2
                e_tot += dt * (tw + prev[2]) / 2
            prev = (t, cw, tw)
            with live.get_lock():
                live[0], live[1], live[2], live[3], live[4] = t, cw or 0.0, tw, temp, fk
                live[5], live[6] = e_core, e_tot
        t_next += period_ns
        wait = t_next - time.monotonic_ns()
        if wait > 0:
            time.sleep(wait / 1e9)
        else:
            t_next = time.monotonic_ns()  # fell behind: don't try to catch up
    out_q.put(rows)


class Sampler:
    def __init__(self, rate_hz=50, live=None):
        self.rate_hz = rate_hz
        self.live = live
        self._p = None

    def start(self):
        self._stop = mp.Event()
        self._q = mp.Queue()
        self._p = mp.Process(target=_worker,
                             args=(self._stop, self._q, self.rate_hz, self.live), daemon=True)
        self._p.start()

    def stop(self):
        self._stop.set()
        rows = self._q.get(timeout=30)  # read before join (large data)
        self._p.join(timeout=5)
        return rows


def summarize(rows):
    if len(rows) < 2:
        return "too few samples"
    dur = (rows[-1][0] - rows[0][0]) / 1e9
    gaps = [(b[0] - a[0]) / 1e6 for a, b in zip(rows, rows[1:])]
    core = [r[3] for r in rows if r[3] is not None]
    tot = [r[4] for r in rows]
    return (f"{len(rows)} samples in {dur:.2f} s -> {len(rows) / dur:.1f} Hz | "
            f"max gap {max(gaps):.1f} ms | core {sum(core) / len(core):.2f} W | "
            f"all rails {sum(tot) / len(tot):.2f} W | temp {rows[-1][5]:.1f} C")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--rate", type=float, default=50)
    a = ap.parse_args()
    s = Sampler(a.rate)
    s.start()
    time.sleep(a.seconds)
    print(summarize(s.stop()))
