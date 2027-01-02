"""Collects the saved experiments into one file for the technical web page.

Run on the laptop after adding or changing experiment data:
    python eoh-ai-heat/tools/make_technical_data.py
Reads the experiment folders next to eoh-ai-heat/ and writes eoh-ai-heat/dut/web/technical_data.js.
"""
import csv
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
CODE = Path(__file__).resolve().parent.parent
ROOT = CODE.parent
sys.path.insert(0, str(CODE))
from dut.traces import compact  # noqa: E402

EXPS = {"E1": ROOT / "E1 - Chip speed", "E2": ROOT / "E2 - Reading vs writing"}
OUT = CODE / "dut" / "web" / "technical_data.js"


def rows(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def core_voltage(path, t0, t1):
    """Average core voltage between two times (ns)."""
    v = [float(r["core_v"]) for r in rows(path) if r["core_v"] and t0 <= int(r["t_ns"]) <= t1]
    return sum(v) / len(v)


def main():
    runs, traces = [], {}
    for exp, folder in EXPS.items():
        for r in sorted(rows(folder / f"{exp} all 50 runs.csv"), key=lambda r: r["run_id"]):
            rid = r["run_id"]
            sp, tp = (folder / "Recordings" / f"{k}_{rid}.csv" for k in ("samples", "tokens"))
            traces[rid] = compact(sp, tp)
            tk = [int(x["t_ns"]) for x in rows(tp)]
            n = {k: float(r[k]) for k in (
                "freq_khz", "arm_mhz", "start_temp_c", "peak_temp_c", "prompt_n", "predicted_n", "prefill_ms",
                "decode_ms", "E_prefill_core_j", "E_decode_core_j", "E_answer_wall_j", "E_decode_wall_j",
                "achieved_hz", "max_gap_ms")}
            runs.append({
                "id": rid, "exp": exp, "ghz": n["freq_khz"] / 1e6, "arm_mhz": n["arm_mhz"],
                "start_c": n["start_temp_c"], "peak_c": n["peak_temp_c"],
                "n_read": int(n["prompt_n"]), "n_write": int(n["predicted_n"]),
                "read_ms": n["prefill_ms"], "write_ms": n["decode_ms"],
                "read_core_j": round(n["E_prefill_core_j"], 4), "write_core_j": round(n["E_decode_core_j"], 4),
                "read_wall_j": round(n["E_answer_wall_j"] - n["E_decode_wall_j"], 4),
                "write_wall_j": round(n["E_decode_wall_j"], 4),
                "write_v": round(core_voltage(sp, tk[1], tk[-1]), 4),
                "hz": n["achieved_hz"], "gap_ms": n["max_gap_ms"],
                "throttled": r["throttled_any"] == "True", "ok": r["ok"] == "True"})
    mem = max((ROOT / "Memory test").glob("MEM_*[0-9].json"))
    cal = json.loads((ROOT / "Calibration" / "calib.json").read_text())
    data = {
        "calib": {k: cal[k] for k in ("a", "b", "r2", "max_residual_w", "n", "when")},
        "calib_points": [{"ghz": int(r["freq_khz"]) / 1e6, "load": r["load"], "meter_w": float(r["fnb58_w"]),
                          "pi_w": float(r["pmic_total_w"]), "used": r["used"] == "True"}
                         for r in rows(ROOT / "Calibration" / cal["csv"])],
        "memory": [{"ghz": r["freq_khz"] / 1e6, **{k: r[k] for k in ("calc_ghz", "read_gbs", "ram_ns", "l3_ns")}}
                   for r in json.loads(mem.read_text())["runs"] if not r["problem"]],
        "runs": runs, "traces": traces,
    }
    OUT.write_text("// Made by tools/make_technical_data.py. Don't edit by hand.\nwindow.TECH = "
                   + json.dumps(data, separators=(",", ":"), ensure_ascii=False) + ";\n",
                   encoding="utf-8", newline="\n")
    print(f"{len(runs)} runs, {len(data['memory'])} memory tests -> {OUT.name}, {OUT.stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    main()
