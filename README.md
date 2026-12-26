# How hot is an AI's thought?

This project runs a small AI model (Llama 3.2 1B) on a Raspberry Pi 5 with no internet connection, and measures the energy, time and heat behind each answer. It is being built as an exhibit for the 2027 Engineering Open House at the University of Illinois.

This page explains what each code file is for. For the experiments and results, read the [progress report](Progress%20report.pdf).

## How the pieces fit together

When a visitor presses "Ask the AI":

1. The **web page** sends the question and chip speed to the **web server** on the Pi.
2. The **run manager** sets the chip speed and starts the **sampler**, which records power and temperature.
3. The **AI client** sends the question to the AI and notes when each token (a word or piece of a word) arrives.
4. The run manager combines the power readings with those times to get the energy used, then saves the result.
5. Meanwhile, the web page asks the server for updates and shows the answer live.

```mermaid
flowchart LR
    page["Web page<br>index.html"] --> agent["Web server<br>agent.py"]
    sweep["Experiments<br>sweep.py"] --> agent
    agent --> run["Run manager<br>run_manager.py"]
    run --> freq["Chip speed<br>freq_ctl.py"]
    run --> sampler["Power and heat<br>sampler.py"]
    run --> client["AI client<br>llm_client.py"]
    client --> llama["The AI<br>llama-server"]
```

The Pi's chip has four cores. The AI uses cores 1 to 3, and the measuring software uses core 0, so that measuring disturbs the AI as little as possible.

## The code files

All the code is in [`eoh-ai-heat`](eoh-ai-heat).

### Used for every answer

| File | What it is for |
|---|---|
| [`dut/run_manager.py`](eoh-ai-heat/dut/run_manager.py) | Carries out one complete measured run: sets the speed, records a short rest, asks the question, calculates the energy for reading and writing, checks the data, and saves it. |
| [`dut/sampler.py`](eoh-ai-heat/dut/sampler.py) | Reads the Pi's power, temperature and clock sensors. It aims for 50 readings a second and reached about 37 in the experiments. Readings stay in memory until the run ends, so saving files can't disturb the measurement. |
| [`dut/llm_client.py`](eoh-ai-heat/dut/llm_client.py) | Sends one question to the AI and records when each token arrives. Its settings make the AI answer the same way each time and read the whole question from scratch. |
| [`dut/freq_ctl.py`](eoh-ai-heat/dut/freq_ctl.py) | Holds the chip at one speed, from 1.5 to 2.4 GHz, and reads back the real speed. |

### The exhibit screen

| File | What it is for |
|---|---|
| [`dut/agent.py`](eoh-ai-heat/dut/agent.py) | The web server on the Pi. It delivers the web page, starts runs, reports live readings, and allows only one run at a time. |
| [`dut/web/index.html`](eoh-ai-heat/dut/web/index.html) | The page visitors see, with question buttons, a speed slider, the live answer, and energy and temperature. If it can't reach the Pi when it opens, it shows simulated numbers with a "Demo" banner. |

### Experiments and accuracy

| File | What it is for |
|---|---|
| [`dut/sweep.py`](eoh-ai-heat/dut/sweep.py) | Runs experiments 1 and 2: ten chip speeds, five times each, in shuffled order. It can continue after an interruption, and prints a results table at the end. |
| [`dut/calibrate.py`](eoh-ai-heat/dut/calibrate.py) | Compares the Pi's own power readings with a USB power meter, then finds the formula that converts one into the other. |
| [`dut/memtest.py`](eoh-ai-heat/dut/memtest.py) | Tests memory speed without the AI, to find out why writing gets slower at 2.0 GHz. It builds and runs `memtest.c` at each chip speed. |
| [`dut/memtest.c`](eoh-ai-heat/dut/memtest.c) | The test itself: calculation speed, memory reading speed, and the waiting time for main memory and the shared cache. It is written in C because Python is too slow for this. |

### Setup files

| File | What it is for |
|---|---|
| [`experiments/questions.yaml`](eoh-ai-heat/experiments/questions.yaml) | The questions visitors can choose from, and the long text used in experiment 2. |
| [`systemd/llama-server.service`](eoh-ai-heat/systemd/llama-server.service) | Starts the AI when the Pi turns on. |
| [`systemd/dut-agent.service`](eoh-ai-heat/systemd/dut-agent.service) | Starts the web server when the Pi turns on. |
| [`dut/__init__.py`](eoh-ai-heat/dut/__init__.py) | Tells Python that `dut` is a package. It contains only a one-line description. "DUT" means "device under test", which here is the Pi. |
| [`README_phase4.md`](eoh-ai-heat/README_phase4.md) | Working notes with the commands for running and testing each part. |

## Needed on the Pi but not stored here

- **llama.cpp**: the program that runs the AI.
- **The model file**: `Llama-3.2-1B-Instruct-Q4_K_M.gguf`, about 771 MB.
- **Python packages**: FastAPI, Uvicorn, Pydantic and PyYAML.
- **Other tools**: `stress-ng` for calibration and `gcc` for the memory test.

## The data folders

| Folder | What is inside |
|---|---|
| [`E1 - Chip speed`](E1%20-%20Chip%20speed) | Experiment 1: how chip speed affects the energy and time per token. |
| [`E2 - Reading vs writing`](E2%20-%20Reading%20vs%20writing) | Experiment 2: how reading a question compares with writing an answer. |
| [`Memory test`](Memory%20test) | The memory speed results. |
| [`Calibration`](Calibration) | The comparison with the USB power meter. |
| [`Other runs`](Other%20runs) | Early tests and unfinished experiments. |

In the `Recordings` folders, each run has two files with the same date and time in their names:

- `samples_….csv` holds every sensor reading.
- `tokens_….csv` holds the time each token arrived.

## Where to start reading the code

Start with `run()` in `run_manager.py`, because it follows one answer from start to finish. Then read `sampler.py` to see where the power numbers come from, and `sweep.py` to see how single runs become an experiment.
