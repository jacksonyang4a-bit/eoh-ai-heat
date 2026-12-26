"""Runs one complete, measured AI request.

One run = (optional) wait for start temperature -> lock frequency -> start sampler
-> idle window -> send prompt -> last token -> tail window -> stop sampler
-> check the data -> save three files and one summary row.

Needs root (frequency control):
  sudo python3 -m dut.run_manager --q 1 --freq 2400000 --cooling C1 --warmup
"""
import argparse
import csv
import os
import time
from pathlib import Path

import yaml

from . import freq_ctl, llm_client
from .sampler import HEADER, Sampler, read_temp

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "raw"
QFILE = ROOT / "experiments" / "questions.yaml"
RUNS_CSV = DATA / "runs.csv"
CALIB = ROOT / "data" / "calib" / "calib.json"


def load_calib():
    """Latest FNB58 calibration: wall_W = a * PMIC_all_rails_W + b. None if not calibrated yet."""
    try:
        import json
        with open(CALIB) as f:
            c = json.load(f)
        return {"a": float(c["a"]), "b": float(c["b"]), "when": c.get("when"), "r2": c.get("r2")}
    except (OSError, ValueError, KeyError):
        return None

RUN_FIELDS = [
    "run_id", "experiment", "prompt_id", "freq_khz", "arm_mhz", "cooling", "threads",
    "n_predict", "rate_hz", "start_temp_c", "end_temp_c", "peak_temp_c", "room_temp_c",
    "prompt_n", "predicted_n", "finish", "prefill_ms", "decode_ms",
    "server_prompt_ms", "server_predicted_ms",
    "idle_core_w", "idle_total_w",
    "E_prefill_core_j", "E_decode_core_j", "E_prefill_total_j", "E_decode_total_j",
    "E_answer_total_j", "E_answer_wall_j", "E_decode_wall_j", "idle_wall_w", "calib_when",
    "E_prefill_core_dyn_j", "E_decode_core_dyn_j",
    "J_per_out_token_core", "J_per_out_token_total", "J_per_out_token_wall",
    "samples", "achieved_hz", "max_gap_ms", "throttled_any", "throttled_start", "throttled_end",
    "ok", "problems", "notes",
]


def load_prompts():
    """Read experiments/questions.yaml. Tolerates a few layouts:
    questions as a list of {id, text} (or q/prompt/question), or as a {id: text} map."""
    with open(QFILE) as f:
        q = yaml.safe_load(f)
    suffix = q.get("suffix", "")
    items = q.get("questions", [])
    prompts = {}
    if isinstance(items, dict):
        for k, v in items.items():
            prompts[str(k)] = str(v) + suffix
    else:
        for i, item in enumerate(items, 1):
            if isinstance(item, str):
                prompts[str(i)] = item + suffix
            else:
                text = item.get("text") or item.get("prompt") or item.get("question") or item.get("q")
                prompts[str(item.get("id", i))] = text + suffix
    long_text = q.get("long_prompt") or q.get("long_text")
    if long_text:
        prompts[str(q.get("long_prompt_id", "E2"))] = " ".join(long_text.split())
    return prompts


def load_questions():
    """Question texts for the dashboard (without the answer-format suffix)."""
    with open(QFILE) as f:
        q = yaml.safe_load(f)
    suffix = q.get("suffix", "")
    full = load_prompts()
    out = []
    for k, v in full.items():
        if k == str(q.get("long_prompt_id", "E2")):
            out.append({"id": k, "text": "Summarize a paragraph about chips",
                        "long": True, "passage": v})
        else:
            out.append({"id": k, "text": v[:-len(suffix)] if suffix and v.endswith(suffix) else v,
                        "long": False})
    return out


def _owner():
    """Files written under sudo should still belong to the normal user."""
    return int(os.environ.get("SUDO_UID", os.getuid())), int(os.environ.get("SUDO_GID", os.getgid()))


def _chown(path):
    if os.geteuid() == 0:
        uid, gid = _owner()
        os.chown(path, uid, gid)


def integrate(rows, t0, t1, col):
    """Energy in joules: trapezoid integral of power column `col` between t0 and t1 (ns)."""
    pts = [(r[0], r[col]) for r in rows if t0 <= r[0] <= t1 and r[col] is not None]
    return sum((b[0] - a[0]) / 1e9 * (a[1] + b[1]) / 2 for a, b in zip(pts, pts[1:]))


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def wait_for_temp(target_c, tol_c=2.0, timeout_s=900):
    """Wait until the chip is within tol_c above target_c (it can only cool by idling)."""
    t0 = time.time()
    while read_temp() > target_c + tol_c:
        if time.time() - t0 > timeout_s:
            raise TimeoutError(f"chip did not cool to {target_c}+{tol_c} C in {timeout_s} s")
        time.sleep(2)


def run(prompt_id, freq_khz, cooling, n_predict=64, start_temp=None, rate_hz=50,
        idle_s=3.0, tail_s=3.0, experiment="manual", room_temp=None, notes="", save=True,
        live=None, on_event=None):
    """on_event(kind, **data) gets live progress: ("phase", name=...) and ("token", text=...).
    Phases: setting_speed, cooling, resting, reading, writing, finishing."""
    emit = on_event or (lambda kind, **data: None)
    prompts = load_prompts()
    prompt = prompts[str(prompt_id)]

    if start_temp is not None:
        # Cool at the slowest speed (lowest voltage) so every run waits the same way,
        # then switch to this run's speed just before measuring.
        freq_ctl.set_freq(freq_ctl.available()[0], settle_s=0.5)
        emit("phase", name="cooling", target=start_temp + 2.0)
        wait_for_temp(start_temp)
    emit("phase", name="setting_speed")
    arm_hz = freq_ctl.set_freq(freq_khz)
    start_temp_c = read_temp()

    sampler = Sampler(rate_hz, live=live)
    sampler.start()
    emit("phase", name="resting")
    time.sleep(idle_s)

    first = [True]

    def _tok(t, text):
        if first[0]:
            first[0] = False
            emit("phase", name="writing")
        emit("token", text=text)

    emit("phase", name="reading")
    try:
        r = llm_client.ask(prompt, n_predict=n_predict, on_token=_tok)
        emit("phase", name="finishing")
        time.sleep(tail_s)
    finally:
        rows = sampler.stop()

    # ---- analysis -------------------------------------------------------------
    C_CORE, C_TOTAL, C_TEMP = HEADER.index("core_w"), HEADER.index("total_w"), HEADER.index("temp_c")
    idle_rows = [x for x in rows if r["t_send"] - idle_s * 1e9 <= x[0] < r["t_send"]]
    idle_core = mean(x[C_CORE] for x in idle_rows)
    idle_total = mean(x[C_TOTAL] for x in idle_rows)

    pre_s = (r["t_first"] - r["t_send"]) / 1e9
    dec_s = (r["t_last"] - r["t_first"]) / 1e9
    e_pre = integrate(rows, r["t_send"], r["t_first"], C_CORE)
    e_dec = integrate(rows, r["t_first"], r["t_last"], C_CORE)
    e_dec_tot = integrate(rows, r["t_first"], r["t_last"], C_TOTAL)
    e_pre_tot = integrate(rows, r["t_send"], r["t_first"], C_TOTAL)
    n_out = r["timings"].get("predicted_n") or len(r["tokens"])

    gaps = [(b[0] - a[0]) / 1e6 for a, b in zip(rows, rows[1:])] or [0]
    dur = (rows[-1][0] - rows[0][0]) / 1e9 if len(rows) > 1 else 0
    # get_throttled: low bits (0x1-0x8) = happening NOW; 0x10000-0x80000 = happened since boot.
    thr_ints = [int(x[-1], 16) for x in rows if x[-1]]
    thr_start = hex(thr_ints[0]) if thr_ints else ""
    thr_end = hex(thr_ints[-1]) if thr_ints else ""
    throttled_any = any(v & 0xF for v in thr_ints)                      # live during the run
    new_sticky = (thr_ints[-1] & ~thr_ints[0]) & 0xF0000 if thr_ints else 0  # first happened during the run

    problems = []
    if r["finish"] != "stop":
        problems.append(f"finish={r['finish']}")
    if max(gaps) > max(120, 3 * 1000 / rate_hz):     # a missed reading or two is harmless
        problems.append(f"gap {max(gaps):.0f} ms")
    if throttled_any:
        problems.append("throttled during run")
    if new_sticky:
        problems.append(f"new throttle flag {hex(new_sticky)}")
    if abs(arm_hz / 1000 - freq_khz) > 0.02 * freq_khz:
        problems.append("freq mismatch")
    if not idle_rows:
        problems.append("no idle samples")

    cal = load_calib()
    if cal:
        e_dec_wall = cal["a"] * e_dec_tot + cal["b"] * dec_s
        e_ans_wall = cal["a"] * (e_pre_tot + e_dec_tot) + cal["b"] * (pre_s + dec_s)
        idle_wall = cal["a"] * idle_total + cal["b"] if idle_total is not None else None
    else:
        e_dec_wall = e_ans_wall = idle_wall = None

    run_id = time.strftime("%Y%m%d-%H%M%S")
    s = {
        "run_id": run_id, "experiment": experiment, "prompt_id": prompt_id,
        "freq_khz": freq_khz, "arm_mhz": round(arm_hz / 1e6, 1), "cooling": cooling,
        "threads": 3, "n_predict": n_predict, "rate_hz": rate_hz,
        "start_temp_c": start_temp_c, "end_temp_c": rows[-1][C_TEMP],
        "peak_temp_c": max(x[C_TEMP] for x in rows), "room_temp_c": room_temp or "",
        "prompt_n": r["timings"].get("prompt_n"), "predicted_n": n_out, "finish": r["finish"],
        "prefill_ms": round(pre_s * 1000, 1), "decode_ms": round(dec_s * 1000, 1),
        "server_prompt_ms": r["timings"].get("prompt_ms"),
        "server_predicted_ms": r["timings"].get("predicted_ms"),
        "idle_core_w": idle_core, "idle_total_w": idle_total,
        "E_prefill_core_j": e_pre, "E_decode_core_j": e_dec,
        "E_prefill_total_j": e_pre_tot, "E_decode_total_j": e_dec_tot,
        "E_answer_total_j": e_pre_tot + e_dec_tot,
        "E_answer_wall_j": e_ans_wall, "E_decode_wall_j": e_dec_wall, "idle_wall_w": idle_wall,
        "calib_when": cal["when"] if cal else "",
        "E_prefill_core_dyn_j": e_pre - (idle_core or 0) * pre_s,
        "E_decode_core_dyn_j": e_dec - (idle_core or 0) * dec_s,
        "J_per_out_token_core": e_dec / n_out if n_out else None,
        "J_per_out_token_total": e_dec_tot / n_out if n_out else None,
        "J_per_out_token_wall": e_dec_wall / n_out if (n_out and e_dec_wall is not None) else None,
        "samples": len(rows), "achieved_hz": round(len(rows) / dur, 1) if dur else 0,
        "max_gap_ms": round(max(gaps), 1), "throttled_any": throttled_any,
        "throttled_start": thr_start, "throttled_end": thr_end,
        "ok": not problems, "problems": ";".join(problems), "notes": notes,
    }

    if save:
        DATA.mkdir(parents=True, exist_ok=True)
        _chown(DATA.parent)   # data/ itself must stay writable for the normal user
        _chown(DATA)
        sp = DATA / f"samples_{run_id}.csv"
        with open(sp, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(HEADER)
            w.writerows(rows)
        tp = DATA / f"tokens_{run_id}.csv"
        with open(tp, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["t_ns", "text"])
            w.writerow([r["t_send"], "<SEND>"])
            w.writerows(r["tokens"])
        _rotate_if_header_changed()
        new = not RUNS_CSV.exists()
        with open(RUNS_CSV, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=RUN_FIELDS)
            if new:
                w.writeheader()
            w.writerow(s)
        for p in (sp, tp, RUNS_CSV):
            _chown(p)
    s["text"] = r["text"]
    return s


def _rotate_if_header_changed():
    """If runs.csv was written with older columns, keep it under another name."""
    if RUNS_CSV.exists():
        with open(RUNS_CSV) as f:
            first = f.readline().strip()
        if first != ",".join(RUN_FIELDS):
            RUNS_CSV.rename(RUNS_CSV.with_name(f"runs_old_{time.strftime('%Y%m%d-%H%M%S')}.csv"))


def read_runs(limit=1000):
    """All saved runs (newest last), as dicts, from runs.csv and any rotated older files."""
    rows = []
    for p in sorted(DATA.glob("runs_old_*.csv")) + ([RUNS_CSV] if RUNS_CSV.exists() else []):
        with open(p) as f:
            rows.extend(csv.DictReader(f))
    return rows[-limit:]


def warmup(freq_khz):
    """One throwaway request so the first measured run isn't slowed by cold caches."""
    freq_ctl.set_freq(freq_khz)
    llm_client.ask("Say hello.", n_predict=8)


def _fmt(v):
    return f"{v:.3f}" if isinstance(v, float) else str(v)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="One measured AI run")
    ap.add_argument("--q", default="1", help="question id (1-4) or E2")
    ap.add_argument("--freq", type=int, default=2400000, help="kHz, e.g. 1800000")
    ap.add_argument("--cooling", default="C1", help="C0 bare, C1 heatsink, C2 heatsink+fan")
    ap.add_argument("--n", type=int, default=64, help="max output tokens")
    ap.add_argument("--start-temp", type=float, default=None, help="wait until chip <= this +2 C")
    ap.add_argument("--rate", type=float, default=50, help="sampler Hz")
    ap.add_argument("--room", type=float, default=None, help="room temperature C")
    ap.add_argument("--warmup", action="store_true", help="do one throwaway request first")
    ap.add_argument("--nosave", action="store_true")
    ap.add_argument("--notes", default="")
    a = ap.parse_args()

    if a.warmup:
        warmup(a.freq)
    s = run(a.q, a.freq, a.cooling, n_predict=a.n, start_temp=a.start_temp, rate_hz=a.rate,
            room_temp=a.room, notes=a.notes, save=not a.nosave)
    print("ANSWER:", s.pop("text"), "\n")
    for k in ("run_id", "ok", "problems", "arm_mhz", "start_temp_c", "peak_temp_c",
              "prompt_n", "predicted_n", "finish", "prefill_ms", "decode_ms",
              "idle_core_w", "E_prefill_core_j", "E_decode_core_j", "E_decode_total_j", "E_answer_total_j",
              "J_per_out_token_core", "J_per_out_token_total", "J_per_out_token_wall", "E_answer_wall_j",
              "samples", "achieved_hz", "max_gap_ms", "throttled_any", "throttled_start", "throttled_end"):
        print(f"{k:>24}: {_fmt(s[k])}")
