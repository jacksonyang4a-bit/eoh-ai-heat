"""E3: how fast the chip heats up and cools down, with three kinds of cooling.

Cooling setups (one session each, because changing them means touching the Pi):
  C1  heatsink, fan off
  C2  heatsink, separate fan on for the whole session
  C0  bare chip

Each run, at one locked chip speed:
  settle   wait until the temperature stops changing
  rest     1 min without work (the starting point)
  heat     15 min: the AI answers the same short question again and again
  cool     15 min without work
A session is 2 speeds x 3 repeats in shuffled order, about 4 hours.

Close the dashboard tab first, and write down the room temperature. Start:
    cd ~/eoh-ai-heat && nohup python3 -m dut.thermal --cooling C1 --room 22.5 > E3_C1.log 2>&1 &
Watch:   tail -f ~/eoh-ai-heat/E3_C1.log     (Ctrl+C stops watching, not the experiment)
Continue after an interruption:   same command plus --resume
Note the room temperature again:  python3 -m dut.thermal --room-now 23.0
Table of all setups so far:       python3 -m dut.thermal --summary

Files in data/thermal/:
  E3_<setup>_<time>.json            plan, progress and results
  E3_<setup>_<time>_run<n>.csv      one row per second: phase, temperature, power, chip speed
  E3_<setup>_<time>_run<n>_ai.csv   one row per answer: writing speed
  room.csv                          room temperatures;   E3_summary.csv   the table
"""
import argparse
import csv
import json
import random
import statistics as st
import threading
import time

from . import llm_client
from .run_manager import load_prompts
from .sampler import Sampler, read_temp
from .sweep import ROOT, SWEEPS, call, log, only_one, save

OUT = ROOT / "data" / "thermal"
SPEEDS = (1500000, 2400000)
QUESTION = "3"           # the same question as E1, so writing speeds can be compared
RATE_HZ = 10             # temperature changes slowly; this keeps core 0 almost free
TOO_HOT_C = 90           # the Pi slows itself down from 80 to 85 C; above this, stop the work
SETTLE_MIN_S, SETTLE_MAX_S = 180, 1500
ROW = ("t_s", "phase", "temp_c", "core_w", "total_w", "freq_khz", "arm_mhz", "throttled")


def settle():
    """Wait until two 1 min averages, 2 min apart, differ by less than 0.25 C."""
    t0 = time.monotonic()
    temps = []
    while True:
        now = time.monotonic() - t0
        temps.append((now, read_temp()))
        new = [c for t, c in temps if t > now - 60]
        old = [c for t, c in temps if now - 180 < t <= now - 120]
        if now >= SETTLE_MIN_S and old and abs(st.mean(new) - st.mean(old)) < 0.25:
            return True
        if now > SETTLE_MAX_S:
            return False
        time.sleep(2)


class Worker:
    """Keeps the AI writing until told to stop."""
    def __init__(self, prompt):
        self.prompt, self.answers, self.errors = prompt, [], []
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _loop(self):
        while not self._stop.is_set():
            try:
                r = llm_client.ask(self.prompt, n_predict=64)
                n, ms = r["timings"]["predicted_n"], r["timings"]["predicted_ms"]
                self.answers.append((r["t_end"], n, ms / n))
            except Exception as e:
                self.errors.append(str(e))
                if len(self.errors) >= 5:
                    return
                time.sleep(1)

    def alive(self):
        return self._t.is_alive()

    def stop(self):
        """Lets the current answer finish, so no work is left over in the cooling part."""
        self._stop.set()
        self._t.join(timeout=320)


def per_second(samples, t0, marks):
    """Average the raw samples into one row per second. marks = [(start_ns, phase name), ...]"""
    groups = {}
    for r in samples:
        groups.setdefault((r[0] - t0) // 1_000_000_000, []).append(r)
    rows = []
    for s in sorted(groups):
        g = groups[s]
        def avg(i):
            v = [float(r[i]) for r in g if r[i] not in (None, "")]
            return st.mean(v) if v else None
        flags = 0
        for r in g:
            if r[8]:
                flags |= int(r[8], 16) & 0xF
        arm = avg(7)
        rows.append({"t_s": s, "phase": [p for t, p in marks if t <= g[0][0]][-1],
                     "temp_c": round(avg(5), 3), "core_w": avg(3), "total_w": avg(4),
                     "freq_khz": round(avg(6)), "arm_mhz": round(arm / 1e6, 1) if arm else None,
                     "throttled": flags})
    return rows


def results(rows, answers, freq_khz):
    """The numbers that go in the table. answers = [(seconds since the start of heating, tokens, ms/token)]"""
    part = {p: [r for r in rows if r["phase"] == p] for p in ("rest", "heat", "cool")}
    heat, cool = part["heat"], part["cool"]
    def mean(rs, k):
        v = [r[k] for r in rs if r[k] is not None]
        return st.mean(v) if v else None
    def last(rs, s):
        return [r for r in rs if r["t_s"] > rs[-1]["t_s"] - s]
    t_rest, t_hot, t_end = (mean(last(p, 60), "temp_c") for p in (part["rest"], heat, cool))
    def t63(rs, a, b):
        """Seconds until 63% of the change from a to b has happened."""
        goal = a + 0.632 * (b - a)
        for r in rs:
            if (r["temp_c"] >= goal) if b > a else (r["temp_c"] <= goal):
                return r["t_s"] - rs[0]["t_s"]
        return None
    out = {"rest_c": t_rest, "hot_c": t_hot, "peak_c": max(r["temp_c"] for r in heat), "end_c": t_end,
           "still_rising_c_per_min": (t_hot - mean([r for r in heat if 240 < heat[-1]["t_s"] - r["t_s"] <= 300],
                                                    "temp_c") if heat[-1]["t_s"] - heat[0]["t_s"] > 300 else 0) / 4,
           "heat_t63_s": t63(heat, t_rest, t_hot), "cool_t63_s": t63(cool, heat[-1]["temp_c"], t_end)}
    for k in ("core", "total"):
        p0, p1 = mean(last(part["rest"], 60), k + "_w"), mean(last(heat, 300), k + "_w")
        out[f"rest_{k}_w"], out[f"heat_{k}_w"] = p0, p1
        out[f"c_per_w_{k}"] = (t_hot - t_rest) / (p1 - p0) if p1 - p0 > 0.1 else None
    slow = [r for r in heat if r["throttled"] & 0b110 or
            (r["arm_mhz"] and r["arm_mhz"] < freq_khz / 1000 * 0.98)]
    out["slowed_s"] = len(slow)
    out["first_slowed_s"] = slow[0]["t_s"] - heat[0]["t_s"] if slow else None
    end = heat[-1]["t_s"] - heat[0]["t_s"]
    early, late = [m for t, n, m in answers if t <= 60], [m for t, n, m in answers if t > end - 120]
    out["ms_per_tok_first_min"] = st.mean(early) if early else None
    out["ms_per_tok_last_2min"] = st.mean(late) if late else None
    return out


def one_run(plan, item, stem):
    freq, problems = item["freq_khz"], []
    while call("/status")["busy"]:
        log("  the dashboard is running a question, waiting 30 s…")
        time.sleep(30)
    seq = call("/live")["seq"]
    call("/idle", {"freq_khz": freq})
    log("  waiting for a steady temperature…")
    if not settle():
        problems.append("temperature not steady at the start")

    sampler = Sampler(RATE_HZ)
    sampler.start()
    worker, samples = None, []
    try:
        t0 = time.monotonic_ns()
        time.sleep(plan["rest_s"])
        t_heat = time.monotonic_ns()
        log(f"  heating from {read_temp():.1f} °C…")
        worker = Worker(load_prompts()[QUESTION])
        while time.monotonic_ns() < t_heat + plan["heat_s"] * 1e9:
            if read_temp() >= TOO_HOT_C:
                problems.append(f"stopped early: chip reached {TOO_HOT_C} C")
                break
            if not worker.alive():
                break
            time.sleep(1)
        worker.stop()
        t_cool = time.monotonic_ns()
        log(f"  cooling from {read_temp():.1f} °C…")
        time.sleep(plan["cool_s"])
    finally:
        if worker:
            worker.stop()
        samples = sampler.stop()

    rows = per_second([r for r in samples if r[0] >= t0], t0,
                      [(t0, "rest"), (t_heat, "heat"), (t_cool, "cool")])
    answers = [((t - t_heat) / 1e9, n, m) for t, n, m in worker.answers]
    with open(OUT / f"{stem}.csv", "w", newline="") as f:
        w = csv.DictWriter(f, ROW)
        w.writeheader()
        w.writerows(rows)
    with open(OUT / f"{stem}_ai.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(("end_s_after_heating_began", "tokens", "ms_per_token"))
        w.writerows((round(a, 2), n, round(m, 3)) for a, n, m in answers)

    if call("/live")["seq"] != seq:
        problems.append("someone used the dashboard during the run")
    if worker.errors:
        problems.append(f"{len(worker.errors)} AI error(s): {worker.errors[0][:80]}")
    if any(r["throttled"] & 1 for r in rows):
        problems.append("power supply voltage too low")
    if any(abs(r["freq_khz"] / freq - 1) > 0.01 for r in rows if r["phase"] == "rest"):
        problems.append("wrong chip speed at the start")
    gap = max((b["t_s"] - a["t_s"] for a, b in zip(rows, rows[1:])), default=0)
    if gap > 3:
        problems.append(f"{gap} s without readings")
    return results(rows, answers, freq), problems


def newest(cooling):
    found = sorted(OUT.glob(f"E3_{cooling}_*-*[0-9].json"))
    found = [p for p in found if "_run" not in p.name]
    return found[-1] if found else None


def note_room(c):
    path = OUT / "room.csv"
    new = not path.exists()
    with open(path, "a") as f:
        if new:
            f.write("time,room_c\n")
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},{c}\n")


def summarize():
    table = []
    for cooling in ("C0", "C1", "C2"):
        path = newest(cooling)
        if not path:
            continue
        plan = json.loads(path.read_text())
        for f in sorted({x["freq_khz"] for x in plan["runs"]}):
            rs = [x["result"] for x in plan["runs"] if x["freq_khz"] == f and x.get("ok")]
            if not rs:
                continue
            row = {"cooling": cooling, "freq_mhz": f // 1000, "n": len(rs), "room_c": plan["room_c"]}
            for k in rs[0]:
                v = [r[k] for r in rs if r[k] is not None]
                row[k] = st.mean(v) if v else None
                row[k + "_sd"] = st.stdev(v) if len(v) > 1 else None
            table.append(row)
    if not table:
        print("No finished runs yet.")
        return
    with open(OUT / "E3_summary.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, table[0].keys())
        w.writeheader()
        w.writerows(table)
    def n(x, spec):
        return format(x, spec) if x is not None else "-"
    print("\n             resting  hot    rise per W   63% of the change    slowed   ms per token")
    print("       MHz n   °C      °C    (core) °C/W  heating  cooling     down     first min -> last 2 min")
    for r in table:
        print(f"  {r['cooling']}  {r['freq_mhz']} {r['n']}  {r['rest_c']:5.1f}   {r['hot_c']:5.1f}   "
              f"{n(r['c_per_w_core'], '6.1f')}       {n(r['heat_t63_s'], '5.0f')} s  {n(r['cool_t63_s'], '5.0f')} s   "
              f"{r['slowed_s']:5.0f} s   {n(r['ms_per_tok_first_min'], '6.1f')} -> {n(r['ms_per_tok_last_2min'], '.1f')}")
    print(f"\nsaved: {OUT / 'E3_summary.csv'}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cooling", choices=("C0", "C1", "C2"))
    ap.add_argument("--room", type=float, help="room temperature at the start, in °C")
    ap.add_argument("--room-now", type=float, help="only write down the room temperature")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--heat", type=float, default=15, help="minutes")
    ap.add_argument("--cool", type=float, default=15, help="minutes")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--summary", action="store_true")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    SWEEPS.mkdir(parents=True, exist_ok=True)
    if a.summary:
        return summarize()
    if a.room_now is not None:
        note_room(a.room_now)
        return print("Room temperature saved.")
    if not a.cooling or (a.room is None and not a.resume):
        raise SystemExit("Please add the cooling setup and the room temperature, for example: --cooling C1 --room 22.5")

    lock = only_one()        # keep the variable: closing the file would release the lock
    if a.resume:
        path = newest(a.cooling)
        if not path:
            raise SystemExit(f"There is no {a.cooling} session to continue.")
        plan = json.loads(path.read_text())
        log("continuing", path.stem)
    else:
        order = [f for f in SPEEDS for _ in range(a.repeats)]
        random.Random(1).shuffle(order)
        path = OUT / f"E3_{a.cooling}_{time.strftime('%Y%m%d-%H%M%S')}.json"
        plan = {"id": path.stem, "cooling": a.cooling, "room_c": a.room, "rest_s": 60,
                "heat_s": a.heat * 60, "cool_s": a.cool * 60,
                "runs": [{"i": i, "freq_khz": f, "done": False} for i, f in enumerate(order, 1)]}
        save(plan, path)
        log(f"new session {plan['id']}: {len(order)} runs")
    if a.room is not None:
        note_room(a.room)

    before = call("/status")["freq_khz"]
    try:
        for attempt in (1, 2):           # the second time round, only runs with a problem
            todo = [x for x in plan["runs"] if not x.get("ok")]
            t_begin = time.time()
            for k, item in enumerate(todo, 1):
                log(f"run {item['i']} of {len(plan['runs'])}: {item['freq_khz'] // 1000} MHz"
                    + (" (again)" if item["done"] else ""))
                try:
                    res, problems = one_run(plan, item, f"{plan['id']}_run{item['i']}")
                except Exception as e:
                    res, problems = None, [f"{type(e).__name__}: {e}"]
                item.update(done=True, ok=not problems, problems=problems, result=res,
                            finished=time.strftime("%Y-%m-%d %H:%M:%S"))
                save(plan, path)
                left = (time.time() - t_begin) / k * (len(todo) - k) / 60
                if res:
                    log(f"  done: {res['rest_c']:.1f} -> {res['hot_c']:.1f} °C, slowed down for {res['slowed_s']} s  "
                        f"{'; '.join(problems) or 'ok'}  (about {left:.0f} min left)")
                else:
                    log(f"  failed: {'; '.join(problems)}")
    finally:
        try:
            call("/idle", {"freq_khz": before})
        except Exception as e:
            log(f"could not set the chip speed back: {e}")
    log(f"session finished: {sum(bool(x.get('ok')) for x in plan['runs'])} of {len(plan['runs'])} runs ok")
    summarize()
    del lock


if __name__ == "__main__":
    main()
