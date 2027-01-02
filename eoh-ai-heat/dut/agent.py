"""Web server on the Pi: the exhibit dashboard plus a small API.

Started by systemd (dut-agent.service) as root, bound to the Ethernet address only.
Open the dashboard on the laptop:  http://192.168.50.2:8000/

Endpoints
  GET  /              the dashboard page (dut/web/index.html)
  GET  /technical     the technical data page for professors and referees (dut/web/technical.html)
  GET  /live          what is happening right now: phase, answer so far, live sensors, last result
  GET  /questions     question list for the buttons
  GET  /freqs         available CPU frequency steps (kHz)
  GET  /runs          saved runs (for the comparison chart)
  GET  /trace/{run_id} sensor readings and token times of one saved run
  GET  /status        temperature, frequency, throttle flags, busy?
  POST /run           {"prompt_id":"1","freq_khz":2400000,"cooling":"C1",...} -> run summary
  POST /idle          {"freq_khz":1500000} -> lock a frequency and do nothing
  GET  /runs/{run_id} summary row for one saved run

Manual start for testing:
  cd ~/eoh-ai-heat && sudo python3 -m uvicorn dut.agent:app --host 192.168.50.2 --port 8000
"""
import re
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from . import freq_ctl, run_manager, traces
from .sampler import new_live, read_freq_khz, read_now, read_temp, _vcgencmd

WEB = Path(__file__).resolve().parent / "web"
ACTIVE = {"setting_speed", "cooling", "resting", "reading", "writing", "finishing"}

app = FastAPI(title="EOH DUT agent")
_run_lock = threading.Lock()          # one run at a time
_state_lock = threading.Lock()        # protects STATE
LIVE = new_live()                     # shared with the sampler process
STATE = {"phase": "idle", "seq": 0, "text": "", "n_tokens": 0, "params": None,
         "t_run": None, "t_phase": None, "phase_info": {}, "result": None, "error": None}

# Fields of a run summary the dashboard needs
RESULT_KEYS = ["run_id", "prompt_id", "freq_khz", "arm_mhz", "cooling", "start_temp_c",
               "peak_temp_c", "end_temp_c", "prompt_n", "predicted_n", "finish", "prefill_ms",
               "decode_ms", "idle_core_w", "idle_total_w", "E_prefill_core_j", "E_decode_core_j",
               "E_prefill_total_j", "E_decode_total_j", "E_answer_total_j",
               "J_per_out_token_core", "J_per_out_token_total", "E_answer_wall_j", "E_decode_wall_j",
               "J_per_out_token_wall", "ok", "problems", "experiment"]


def _set(**kw):
    with _state_lock:
        STATE.update(kw)


def _event(kind, **data):
    now = time.time()
    with _state_lock:
        if kind == "phase":
            STATE["phase"] = data.get("name")
            STATE["t_phase"] = now
            STATE["phase_info"] = data
        elif kind == "token":
            STATE["text"] += data.get("text", "")
            STATE["n_tokens"] += 1


class RunRequest(BaseModel):
    prompt_id: str = "1"
    freq_khz: int = 2400000
    cooling: str = "C1"
    n_predict: int = 64
    start_temp: float | None = None
    rate_hz: float = 50
    idle_s: float = 3.0
    tail_s: float = 3.0
    experiment: str = "manual"
    room_temp: float | None = None
    notes: str = ""
    warmup: bool = False


class IdleRequest(BaseModel):
    freq_khz: int = 1500000


@app.get("/", response_class=HTMLResponse)
def index():
    # Read on every request, so the page can be edited without restarting the service.
    return (WEB / "index.html").read_text(encoding="utf-8")


@app.get("/technical", response_class=HTMLResponse)
def technical():
    return (WEB / "technical.html").read_text(encoding="utf-8")


@app.get("/technical_data.js")
def technical_data():
    return FileResponse(WEB / "technical_data.js", media_type="text/javascript")


@app.get("/live")
def live():
    with _state_lock:
        st = {k: v for k, v in STATE.items()}
    now = time.time()
    fresh = LIVE[0] > 0 and (time.monotonic_ns() - LIVE[0]) < 1_000_000_000
    if st["phase"] in ACTIVE and fresh:
        sensors = {"core_w": LIVE[1], "total_w": LIVE[2], "temp_c": LIVE[3],
                   "freq_khz": LIVE[4], "e_core_j": LIVE[5], "e_total_j": LIVE[6],
                   "source": "sampler"}
    else:
        try:
            sensors = read_now()
            sensors["source"] = "direct"
        except Exception as e:  # never let a sensor hiccup break the page
            sensors = {"error": str(e)}
    st["sensors"] = sensors
    st["run_elapsed_s"] = now - st["t_run"] if st["t_run"] else None
    st["phase_elapsed_s"] = now - st["t_phase"] if st["t_phase"] else None
    st["busy"] = _run_lock.locked()
    return st


@app.get("/calib")
def calib():
    """Latest FNB58 calibration (wall_W = a * PMIC_W + b), or null."""
    return run_manager.load_calib()


@app.get("/questions")
def questions():
    return run_manager.load_questions()


@app.get("/freqs")
def freqs():
    return freq_ctl.available()


@app.get("/runs")
def runs(limit: int = 1000):
    out = []
    for r in run_manager.read_runs(limit):
        if r.get("ok") != "True":
            continue
        out.append({k: r.get(k) for k in RESULT_KEYS if k in r})
    return out


@app.get("/trace/{run_id}")
def trace(run_id: str):
    if not re.fullmatch(r"\d{8}-\d{6}", run_id):
        raise HTTPException(404, "no such run")
    files = [run_manager.DATA / f"{kind}_{run_id}.csv" for kind in ("samples", "tokens")]
    if not all(f.exists() for f in files):
        raise HTTPException(404, "no such run")
    return traces.compact(*files)


@app.get("/status")
def status():
    return {
        "temp_c": read_temp(),
        "freq_khz": read_freq_khz(),
        "governor": freq_ctl.governor(),
        "throttled": _vcgencmd("get_throttled").strip().split("=")[-1],
        "busy": _run_lock.locked(),
    }


@app.post("/run")
def do_run(req: RunRequest):
    if not _run_lock.acquire(blocking=False):
        raise HTTPException(409, "a run is already in progress")
    try:
        with _state_lock:
            STATE.update(phase="setting_speed", seq=STATE["seq"] + 1, text="", n_tokens=0,
                         params=req.model_dump(), t_run=time.time(), t_phase=time.time(),
                         phase_info={}, result=None, error=None)
        if req.warmup:
            run_manager.warmup(req.freq_khz)
        s = run_manager.run(req.prompt_id, req.freq_khz, req.cooling,
                            n_predict=req.n_predict, start_temp=req.start_temp,
                            rate_hz=req.rate_hz, idle_s=req.idle_s, tail_s=req.tail_s,
                            experiment=req.experiment, room_temp=req.room_temp,
                            notes=req.notes, live=LIVE, on_event=_event)
        result = {k: s.get(k) for k in RESULT_KEYS}
        result["text"] = s.get("text")
        _set(phase="done", t_phase=time.time(), result=result)
        return s
    except Exception as e:
        _set(phase="error", t_phase=time.time(), error=str(e))
        raise HTTPException(500, str(e))
    finally:
        _run_lock.release()


@app.post("/idle")
def idle(req: IdleRequest):
    return {"measured_mhz": freq_ctl.set_freq(req.freq_khz) / 1e6}


@app.get("/runs/{run_id}")
def get_run(run_id: str):
    for row in run_manager.read_runs():
        if row["run_id"] == run_id:
            return row
    raise HTTPException(404, f"run {run_id} not found")
