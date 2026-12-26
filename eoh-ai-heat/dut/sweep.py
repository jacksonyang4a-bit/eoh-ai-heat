"""Sweeps over CPU frequency.

E1: energy per output token (short question).
E2: reading the question (prefill) vs writing the answer (decode), using the long question.

Runs every frequency step several times in a shuffled order, each run starting from the
same chip temperature, through the agent's /run endpoint (so the dashboard shows each run
live, and the agent's one-run-at-a-time lock prevents collisions).

Start E2 (keeps running if SSH closes):
    cd ~/eoh-ai-heat && nohup python3 -m dut.sweep --exp E2 > sweep_E2.log 2>&1 &
Watch:   tail -f ~/eoh-ai-heat/sweep_E2.log     (Ctrl+C stops watching, not the sweep)
Resume after an interruption: same command plus --resume
Show the table again:         python3 -m dut.sweep --exp E2 --summary
Options: --exp E1|E2  --q 3  --n 64  --repeats 5  --start-temp 50  --seed 1  --freqs 1500000,1600000,...

Files: data/sweeps/<exp>_<time>.json (plan + progress), runs land in data/raw/runs.csv
with experiment="<exp>"; the summary is printed and saved as data/sweeps/<exp>_<time>_summary.csv.
"""
import argparse
import csv
import json
import os
import random
import statistics as st
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:          # not on Linux (only happens when testing on a laptop)
    fcntl = None

ROOT = Path(__file__).resolve().parent.parent
SWEEPS = ROOT / "data" / "sweeps"
AGENT = os.environ.get("EOH_AGENT", "http://192.168.50.2:8000")
BUSY_WAIT_S = float(os.environ.get("EOH_BUSY_WAIT", "30"))

# question id, longest answer (tokens). E2's answer is 72 tokens, so 64 would cut it off.
DEFAULTS = {"E1": ("3", 64), "E2": ("E2", 128)}

KEEP = ("run_id", "J_per_out_token_wall", "J_per_out_token_core", "J_per_out_token_total",
        "prompt_n", "predicted_n", "prefill_ms", "decode_ms",
        "E_prefill_core_j", "E_decode_core_j", "E_prefill_total_j", "E_decode_total_j",
        "E_answer_wall_j", "E_decode_wall_j", "peak_temp_c", "start_temp_c", "idle_wall_w", "problems")


def call(path, body=None, timeout=1200):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(AGENT + path, data=data,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def save(plan, path):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(plan, indent=1))
    tmp.replace(path)


def summarize_e1(plan, path):
    by = {}
    for item in plan["runs"]:
        r = item.get("result")
        if not r or not item.get("ok"):
            continue
        by.setdefault(item["freq_khz"], []).append(r)
    rows = []
    for f in sorted(by):
        rs = by[f]
        def col(k):
            return [float(x[k]) for x in rs if x.get(k) not in (None, "")]
        def ms(vals):
            if not vals:
                return (None, None)
            return (st.mean(vals), st.stdev(vals) if len(vals) > 1 else 0.0)
        jw = ms(col("J_per_out_token_wall"))
        jc = ms(col("J_per_out_token_core"))
        mspt = ms([float(x["decode_ms"]) / float(x["predicted_n"]) for x in rs])
        rows.append({"freq_mhz": f // 1000, "n": len(rs),
                     "J_tok_wall_mean": jw[0], "J_tok_wall_sd": jw[1],
                     "J_tok_core_mean": jc[0], "J_tok_core_sd": jc[1],
                     "ms_per_tok_mean": mspt[0], "ms_per_tok_sd": mspt[1],
                     "peak_temp_mean": ms(col("peak_temp_c"))[0],
                     "idle_wall_w_mean": ms(col("idle_wall_w"))[0]})
    out = path.with_name(path.stem + "_summary.csv")
    if rows:
        with open(out, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    def f3(x):
        return "  -  " if x is None else f"{x:.3f}"
    print("\n  MHz  n   J/token (wall)     J/token (core)    ms/token   peak °C")
    for r in rows:
        print(f"  {r['freq_mhz']:>4} {r['n']:>2}   {f3(r['J_tok_wall_mean'])} ± {f3(r['J_tok_wall_sd'])}"
              f"    {f3(r['J_tok_core_mean'])} ± {f3(r['J_tok_core_sd'])}"
              f"    {r['ms_per_tok_mean']:6.1f}    {r['peak_temp_mean']:5.1f}")
    print(f"\nsaved: {out}")


def mean_sd(vals):
    return st.mean(vals), (st.stdev(vals) if len(vals) > 1 else 0.0)


def fit_time(ghz, ms):
    """Least squares for t(f) = N / f + t_fixed. Returns (N, t_fixed, R2).
    N / f is work that speeds up with the clock; t_fixed is time that doesn't (mostly memory)."""
    x = [1 / g for g in ghz]
    mx, my = st.mean(x), st.mean(ms)
    n = sum((a - mx) * (b - my) for a, b in zip(x, ms)) / sum((a - mx) ** 2 for a in x)
    t = my - n * mx
    ss = sum((b - my) ** 2 for b in ms)
    r2 = 1 - sum((b - (n * a + t)) ** 2 for a, b in zip(x, ms)) / ss if ss else 1.0
    return n, t, r2


def summarize_e2(plan, path):
    by = {}
    for item in plan["runs"]:
        r = item.get("result")
        if r and item.get("ok"):
            by.setdefault(item["freq_khz"], []).append(r)
    if not by:
        print("no good runs yet")
        return
    calibrated = all(r.get("E_answer_wall_j") is not None for rs in by.values() for r in rs)
    rows = []
    for f in sorted(by):
        rs = by[f]
        row = {"freq_mhz": f // 1000, "n": len(rs)}
        cols = {
            "read_ms_per_tok": [r["prefill_ms"] / r["prompt_n"] for r in rs],
            "read_J_per_tok_core": [r["E_prefill_core_j"] / r["prompt_n"] for r in rs],
            "write_ms_per_tok": [r["decode_ms"] / r["predicted_n"] for r in rs],
            "write_J_per_tok_core": [r["E_decode_core_j"] / r["predicted_n"] for r in rs],
            "read_core_w": [r["E_prefill_core_j"] / r["prefill_ms"] * 1000 for r in rs],
            "write_core_w": [r["E_decode_core_j"] / r["decode_ms"] * 1000 for r in rs],
            "peak_temp_c": [r["peak_temp_c"] for r in rs],
        }
        if calibrated:
            rd = [r["E_answer_wall_j"] - r["E_decode_wall_j"] for r in rs]
            cols["read_J_per_tok_wall"] = [e / r["prompt_n"] for e, r in zip(rd, rs)]
            cols["write_J_per_tok_wall"] = [r["E_decode_wall_j"] / r["predicted_n"] for r in rs]
            cols["read_share_of_answer"] = [e / r["E_answer_wall_j"] for e, r in zip(rd, rs)]
        for k, v in cols.items():
            row[k + "_mean"], row[k + "_sd"] = mean_sd(v)
        rows.append(row)
    out = path.with_name(path.stem + "_summary.csv")
    with open(out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    kind = "wall" if calibrated else "core"
    label = "whole Pi, at the power cable" if calibrated else "processor only (no calibration found)"
    print(f"\nEnergy per token below: {label}")
    print("             READING the question        WRITING the answer")
    print("   MHz  n    ms/token   J/token          ms/token   J/token         peak C")
    for r in rows:
        rj, wj = f"read_J_per_tok_{kind}", f"write_J_per_tok_{kind}"
        print(f"  {r['freq_mhz']:>4} {r['n']:>2}   {r['read_ms_per_tok_mean']:7.2f}   "
              f"{r[rj + '_mean']:.4f} ± {r[rj + '_sd']:.4f}   {r['write_ms_per_tok_mean']:7.1f}   "
              f"{r[wj + '_mean']:.3f} ± {r[wj + '_sd']:.3f}   {r['peak_temp_c_mean']:6.1f}")
    if len(rows) >= 3:
        ghz = [r["freq_mhz"] / 1000 for r in rows]
        print("\nHow much of the time depends on chip speed?  (fit: time = N / speed + fixed)")
        for name, k in (("reading", "read_ms_per_tok_mean"), ("writing", "write_ms_per_tok_mean")):
            n, t, r2 = fit_time(ghz, [r[k] for r in rows])
            share = n / ghz[-1] / (n / ghz[-1] + t) * 100
            print(f"  {name}: {share:3.0f}% speeds up with the chip at {ghz[-1]:.1f} GHz, "
                  f"fixed part {t:.2f} ms/token, fit R2 {r2:.3f}")
    counts = {(r["prompt_n"], r["predicted_n"]) for rs in by.values() for r in rs}
    print("\ntokens (read, written):", ", ".join(map(str, sorted(counts))),
          "" if len(counts) == 1 else "<- NOT the same in every run, check this")
    print(f"saved: {out}")


def summarize(plan, path):
    (summarize_e2 if plan.get("exp", "E1") == "E2" else summarize_e1)(plan, path)


def do_run(plan, item, redo=False):
    """One measured run. Returns the agent's summary, or None if it failed."""
    exp = plan.get("exp", "E1")
    body = {"prompt_id": plan["q"], "freq_khz": item["freq_khz"], "cooling": plan["cooling"],
            "start_temp": plan["start_temp"], "n_predict": plan.get("n_predict", 64),
            "idle_s": 3.0, "tail_s": 3.0, "experiment": exp,
            "notes": f"{plan['id']} #{item['i']}" + (" redo" if redo else "")}
    return call_patiently(body)


def call_patiently(body, busy_tries=20, error_tries=3):
    """POST /run, waiting while the agent is busy (someone pressed Ask on the dashboard)."""
    while True:
        try:
            return call("/run", body)
        except urllib.error.HTTPError as e:
            if e.code == 409 and busy_tries > 0:
                busy_tries -= 1
                log(f"  Pi is busy with another run, waiting {BUSY_WAIT_S:.0f} s…")
                time.sleep(BUSY_WAIT_S)
                continue
            log(f"  run failed: HTTP {e.code} {e.read()[:200]!r}")
            return None
        except Exception as e:
            log(f"  run failed: {e}")
            error_tries -= 1
            if error_tries <= 0:
                return None
            time.sleep(10)


def store(item, r):
    item["done"] = True
    item["ok"] = bool(r and r.get("ok"))
    item["result"] = {k: r.get(k) for k in KEEP} if r else None


def newest_plan(exp):
    plans = sorted(SWEEPS.glob(f"{exp}_*[0-9].json"))
    if not plans:
        raise SystemExit(f"no {exp} sweep found")
    return plans[-1], json.loads(plans[-1].read_text())


def only_one():
    """Refuse to start while another sweep is running. The lock vanishes when the program ends."""
    fh = open(SWEEPS / ".lock", "w")
    if fcntl:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("Another sweep is already running, so this one did not start. Nothing is broken.")
    return fh


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exp", choices=sorted(DEFAULTS), default="E1")
    ap.add_argument("--q", default=None)
    ap.add_argument("--n", type=int, default=None, help="longest answer, in tokens")
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--start-temp", type=float, default=50.0, help="each run waits until chip <= this + 2 C")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--freqs", default="")
    ap.add_argument("--cooling", default="C1")
    ap.add_argument("--resume", action="store_true", help="continue the newest unfinished sweep")
    ap.add_argument("--summary", action="store_true", help="only print the newest sweep's table")
    a = ap.parse_args()
    SWEEPS.mkdir(parents=True, exist_ok=True)

    if a.summary:
        path, plan = newest_plan(a.exp)
        summarize(plan, path)
        return
    lock = only_one()    # keep the variable: closing the file would release the lock

    if a.resume:
        path, plan = newest_plan(a.exp)
        log("resuming", path.name)
    else:
        q, n = DEFAULTS[a.exp]
        q, n = a.q or q, a.n or n
        freqs = [int(x) for x in a.freqs.split(",")] if a.freqs else call("/freqs")
        order = [f for f in freqs for _ in range(a.repeats)]
        random.Random(a.seed).shuffle(order)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = SWEEPS / f"{a.exp}_{stamp}.json"
        plan = {"id": f"{a.exp}_{stamp}", "exp": a.exp, "q": q, "n_predict": n, "cooling": a.cooling,
                "start_temp": a.start_temp, "seed": a.seed, "repeats": a.repeats, "freqs": freqs,
                "runs": [{"i": i, "freq_khz": f, "done": False} for i, f in enumerate(order)]}
        save(plan, path)
        log(f"new sweep {plan['id']}: {len(order)} runs, question {q}, start temp ≤ {a.start_temp + 2:.0f} °C")

    status = call("/status")
    log(f"Pi now: {status['temp_c']:.1f} °C, throttled {status['throttled']}")
    if not any(item["done"] for item in plan["runs"]):
        log("warm-up run (not counted)…")
        call_patiently({"prompt_id": plan["q"], "freq_khz": plan["runs"][0]["freq_khz"],
                        "cooling": plan["cooling"], "n_predict": plan.get("n_predict", 64),
                        "experiment": f"{a.exp}-warmup", "notes": plan["id"]})

    t_begin = time.time()
    todo = [x for x in plan["runs"] if not x["done"]]
    for k, item in enumerate(todo, 1):
        r = do_run(plan, item)
        store(item, r)
        save(plan, path)
        left = (time.time() - t_begin) / k * (len(todo) - k) / 60
        if r:
            if a.exp == "E2":
                info = f"read {r['prefill_ms'] / 1000:.1f} s, wrote {r['decode_ms'] / 1000:.1f} s"
            else:
                info = f"{(r.get('J_per_out_token_wall') or 0):.3f} J/token"
            log(f"[{k}/{len(todo)}] {item['freq_khz'] // 1000} MHz  ok={item['ok']}  {info}  "
                f"start {r.get('start_temp_c', 0):.1f} °C  {r.get('problems') or ''}  "
                f"(about {left:.0f} min left)")

    bad = [x for x in plan["runs"] if x["done"] and not x.get("ok")]
    if bad:
        log(f"{len(bad)} run(s) were not ok; redoing them once…")
        for item in bad:
            r = do_run(plan, item, redo=True)
            if r:
                store(item, r)
                save(plan, path)

    good = sum(bool(x.get("ok")) for x in plan["runs"])
    log(f"sweep finished in {(time.time() - t_begin) / 60:.0f} min, {good} of {len(plan['runs'])} runs ok")
    summarize(plan, path)
    del lock


if __name__ == "__main__":
    main()
