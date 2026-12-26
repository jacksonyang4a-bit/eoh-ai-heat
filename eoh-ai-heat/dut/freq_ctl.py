"""CPU frequency control for the Raspberry Pi 5.

Writing frequencies needs root, so run with sudo (the agent service runs as root).

Test:  sudo python3 -m dut.freq_ctl            -> list steps
       sudo python3 -m dut.freq_ctl 1800000    -> set 1.8 GHz and confirm
"""
import subprocess
import sys
import time

POLICY = "/sys/devices/system/cpu/cpufreq/policy0"


def _read(name):
    with open(f"{POLICY}/{name}") as f:
        return f.read().strip()


def _write(name, value):
    with open(f"{POLICY}/{name}", "w") as f:
        f.write(str(value))


def available():
    """Frequency steps in kHz, lowest first."""
    return sorted(int(x) for x in _read("scaling_available_frequencies").split())


def governor():
    return _read("scaling_governor")


def set_governor(name="performance"):
    """'performance' makes the CPU run at whatever scaling_max_freq allows."""
    if governor() != name:
        _write("scaling_governor", name)


def actual_arm_hz():
    """Clock the firmware reports, in Hz."""
    out = subprocess.run(["vcgencmd", "measure_clock", "arm"],
                         capture_output=True, text=True).stdout
    return int(out.strip().split("=")[1])


def set_freq(khz, settle_s=2.0):
    """Lock the CPU at one step. Returns the measured clock in Hz."""
    steps = available()
    if khz not in steps:
        raise ValueError(f"{khz} kHz is not one of {steps}")
    set_governor("performance")
    _write("scaling_max_freq", khz)
    time.sleep(settle_s)
    return actual_arm_hz()


def max_freq():
    return available()[-1]


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print("governor:", governor())
        print("steps (kHz):", available())
        print("now:", actual_arm_hz() / 1e6, "MHz")
    else:
        khz = int(sys.argv[1])
        hz = set_freq(khz)
        print(f"set {khz} kHz -> measured {hz / 1e6:.1f} MHz")
