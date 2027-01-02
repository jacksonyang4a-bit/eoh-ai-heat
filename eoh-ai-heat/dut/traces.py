"""Turns one run's two recording files into a small dictionary for the technical web page.

Used by agent.py (new runs, on the Pi) and tools/make_technical_data.py (saved experiments).
Times are milliseconds from the moment the question was sent. Power is what the Pi's own
sensors reported; the web page applies the USB meter calibration.
"""
import csv


def compact(samples_path, tokens_path):
    with open(tokens_path, newline="", encoding="utf-8") as f:
        toks = [(int(r["t_ns"]), r["text"]) for r in csv.DictReader(f)]
    t_send = toks[0][0]                       # first row is always <SEND>
    with open(samples_path, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r["core_w"] and r["total_w"]]

    def ms(t):
        return round((int(t) - t_send) / 1e6)
    return {
        "t": [ms(r["t_ns"]) for r in rows],
        "total_cw": [round(float(r["total_w"]) * 100) for r in rows],   # hundredths of a watt
        "core_cw": [round(float(r["core_w"]) * 100) for r in rows],
        "temp_dc": [round(float(r["temp_c"]) * 10) for r in rows],      # tenths of a degree
        "tokens": [ms(t) for t, _ in toks[1:]],
        "text": "".join(x for _, x in toks[1:]),
    }
