# Working notes: Pi software (DUT side)

How to run and test each part. For what each file is for, see the [main guide](../README.md).

Files (all in `~/eoh-ai-heat/`):

| File | What it does | Test |
|---|---|---|
| `dut/freq_ctl.py` | Locks the CPU at one frequency step (performance governor + scaling_max_freq) and confirms it with `vcgencmd measure_clock arm` | `sudo python3 -m dut.freq_ctl 1800000` |
| `dut/sampler.py` | Separate process on core 0. Reads every PMIC rail, temperature and frequency into memory (aims for 50 times/s, reaches about 37), timestamped with `time.monotonic_ns()` | `python3 -m dut.sampler --seconds 5` |
| `dut/llm_client.py` | Streams one answer from llama-server and timestamps each token (cache_prompt off, temp 0, seed 42) | `python3 -m dut.llm_client` |
| `dut/run_manager.py` | One full measured run: frequency → optional cool-down → sampler → 3 s idle → prompt → 3 s tail → energy per phase → save | `sudo python3 -m dut.run_manager --q 1 --freq 2400000 --warmup` |
| `dut/agent.py` | Web server on 192.168.50.2:8000: the visitor page, the technical page, plus the API that starts runs | `curl http://192.168.50.2:8000/status` from the laptop |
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

## Technical page (for professors and referees)

Open **http://192.168.50.2:8000/technical**, or use the "Technical data" link at the bottom of the visitor page.

- Saved results come from `dut/web/technical_data.js`, so the page also works by opening `technical.html` directly on a computer.
- With the Pi connected it adds live sensors and the recordings of visitors' answers (`GET /trace/{run_id}`).
- "Show each new answer" switches to the newest answer. Picking a run by hand turns it off.
- After new experiment data, run this on the laptop from the EOH folder, then copy `dut/` to the Pi:
  `python eoh-ai-heat/tools/make_technical_data.py`. It reads E1 and E2; a new experiment has to be added to
  `EXPS` in that file and to `EXP` in `technical.html`.
- Close this page as well as the visitor page before a calibration or memory test, because it also reads the sensors.

## Phase 5: calibration (dut/calibrate.py)

FNB58 between the power supply and the Pi; close the dashboard and technical tabs; then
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

## E3: heating and cooling (dut/thermal.py)

One session per cooling setup (C1 heatsink, C2 heatsink + separate fan, C0 bare chip), about 4 hours each.
Close the dashboard tab and note the room temperature, then:
`cd ~/eoh-ai-heat && nohup python3 -m dut.thermal --cooling C1 --room 22.5 > E3_C1.log 2>&1 &`

- Watch: `tail -f ~/eoh-ai-heat/E3_C1.log`. Add `--resume` to continue, `--summary` to print the table of all setups.
- Quick trial (about 15 min): add `--repeats 1 --heat 1 --cool 1`.
- Saves everything in data/thermal/. Runs with a problem are repeated once at the end.

## Fan and camera mount (Fan mount (3D print)/)

Print one of each piece in PA12 nylon (SLS or MJF), at the original size in millimeters. Not PLA, standard resin or layer-printed (FDM) nylon.

| Parts to buy | For | Number |
|---|---|---|
| M3 × 16 mm screws, with washers up to 7 mm wide | fan | 4 |
| M3 × 12 mm screws | camera post | 2 |
| M3 × 8 mm screws | camera cradle | 2 |
| M3 nuts | all the screws above | 8 |
| M2.5 nuts | tops of the four posts | 4 |
| Cable ties up to 2.5 mm wide | camera and wires | a few |

1. Make all four posts 20 mm tall, with at least 5 mm of thread sticking up.
2. Put the plate on with "USB" at the USB end, then add the M2.5 nuts finger-tight.
3. Fit the fan over the fins with its back facing down, because the air comes out of the back. Spin the blades by hand to check that nothing rubs.
4. Bolt the camera post to the plate, then the cradle to the post.
5. Lower the camera in with its lens pointing down. Put one cable tie over the end of its board with the two holes, and tie its wires to the post.

The top of the fan is open. Keep fingers and wires away, and cover it before visitors can reach it.

## Memory speed test (dut/memtest.py + memtest.c)

Checks why writing is slower at 2.0 GHz than at 1.9 GHz. No AI involved: pure calculation, memory reading
speed (3 cores), and waiting time for RAM and the shared cache, at every chip speed × 5, shuffled (about 8 min).
Close the dashboard tab, then `cd ~/eoh-ai-heat && python3 -m dut.memtest`. `--summary` shows the newest table.
Saves data/sweeps/MEM_<time>.json and MEM_<time>_summary.csv.
