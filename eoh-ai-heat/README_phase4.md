# Working notes: Pi software (DUT side)

How to run and test each part. For what each file is for, see the [main guide](../README.md).

Files (all in `~/eoh-ai-heat/`):

| File | What it does | Test |
|---|---|---|
| `dut/freq_ctl.py` | Locks the CPU at one frequency step (performance governor + scaling_max_freq) and confirms it with `vcgencmd measure_clock arm` | `sudo python3 -m dut.freq_ctl 1800000` |
| `dut/sampler.py` | Separate process on core 0. Reads every PMIC rail, temperature and frequency into memory (aims for 50 times/s, reaches about 37), timestamped with `time.monotonic_ns()` | `python3 -m dut.sampler --seconds 5` |
| `dut/llm_client.py` | Streams one answer from llama-server and timestamps each token (cache_prompt off, temp 0, seed 42) | `python3 -m dut.llm_client` |
| `dut/run_manager.py` | One full measured run: frequency → optional cool-down → sampler → 3 s idle → prompt → 3 s tail → energy per phase → save | `sudo python3 -m dut.run_manager --q 1 --freq 2400000 --warmup` |
| `dut/agent.py` | Web server on 192.168.50.2:8000: the exhibit page, plus the API that starts runs | `curl http://192.168.50.2:8000/status` from the laptop |
| `systemd/*.service` | Start llama-server and the agent automatically at boot | `systemctl status llama-server dut-agent` |

Saved data (in `data/raw/`):
- `runs.csv`: one summary row per run (energy, times, temperatures, quality checks)
- `samples_<run_id>.csv`: every sensor sample of that run
- `tokens_<run_id>.csv`: the arrival time of every token

Energy columns:
- `E_prefill_core_j` / `E_decode_core_j`: VDD_CORE energy (∫V·I dt) while reading the prompt / writing the answer
- `E_decode_total_j`: the same for decode, summed over every PMIC rail (a closer match to the whole board)
- `*_dyn_j`: with idle power subtracted (the extra energy the thinking cost)
- `E_answer_wall_j` / `E_decode_wall_j`: energy of the whole Pi at the power cable, using the calibration below (blank if not calibrated)
- `J_per_out_token_*`: decode energy ÷ output tokens (`J_per_out_token_wall` is the key E1 number)

A run is `ok=True` only if the answer finished on its own (`finish=stop`), no sampler gap was over 120 ms (or 3 sample periods, if that is longer), the chip was not throttled or under-voltage during the run (old flags from before the run don't count), the measured clock matched the request within 2%, and there were idle samples.

## Exhibit dashboard (added Dec 26)

Open **http://192.168.50.2:8000/** in Chrome or Edge on the laptop and press **F11** for full screen.
The Pi serves the page itself (`dut/web/index.html`), so it works with no internet.

- Visitors pick a question and a chip speed, then press "Ask the AI".
- The page polls `GET /live` 4×/s: phase, answer text so far, live power/temperature/energy.
- Each run from the page is saved like any other run, tagged `experiment=exhibit`
  (default 2 s rest before, 1.5 s after; change under Settings in the footer).
- Settings (footer, bottom right): cooling label (C0/C1/C2), fair start (wait < 50 °C),
  longest answer, rest/after seconds. Saved in that browser.
- If the page can't reach the Pi it switches to **demo mode** (yellow banner, simulated numbers),
  e.g. when you open the HTML file directly on a computer.
- Edit `dut/web/index.html` and just reload the browser; no restart needed.
  Python changes need `sudo systemctl restart dut-agent`.

## Phase 5: calibration (dut/calibrate.py)

FNB58 between the power supply and the Pi; close the dashboard tab; then
`cd ~/eoh-ai-heat && sudo python3 -m dut.calibrate`. 3 speeds × 4 loads (idle, 1 core, 3 cores, AI),
15 s to settle, then a 60 s window for each step. Note the FNB58's Wh number at both "NOW" prompts and type both in
when the step ends. (`--mode watts` is the older way: 40 s per step, reading the W number by eye.)
Steps with throttling or under-voltage are left out of the fit. Fits FNB58_W = a × PMIC_all_rails_W + b and saves
data/calib/calib_<time>.csv and data/calib/calib.json.

## Sweeps (dut/sweep.py)

- E1 (energy per token vs speed, short question): `nohup python3 -m dut.sweep > sweep.log 2>&1 &`
- E2 (reading vs writing, long question, answers up to 128 tokens): `nohup python3 -m dut.sweep --exp E2 > sweep_E2.log 2>&1 &`
- Add `--resume` to continue an interrupted sweep, `--summary` to print the newest table again.
- A second sweep refuses to start while one is running. If the dashboard is busy, the sweep waits.

## Memory speed test (dut/memtest.py + memtest.c)

Checks why writing is slower at 2.0 GHz than at 1.9 GHz. No AI involved: pure calculation, memory reading
speed (3 cores), and waiting time for RAM and the shared cache, at every chip speed × 5, shuffled (about 8 min).
Close the dashboard tab, then `cd ~/eoh-ai-heat && python3 -m dut.memtest`. `--summary` shows the newest table.
Saves data/sweeps/MEM_<time>.json and MEM_<time>_summary.csv.
