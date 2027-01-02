"""Fan control on the Raspberry Pi Pico (CircuitPython).

Copy this file to the CIRCUITPY drive. It starts by itself whenever the Pico has power.

Pins
  GP15  to the MOSFET board's trigger input; the board switches the fan
  GP10  fan switch: the other side of the switch goes to GND (closed = fan on)
  LED   the Pico's own light is on whenever the fan is on

Commands over USB, one per line: "fan on", "fan off", "fan 60" (percent), "status".
The newest instruction wins, whether it came from the switch or from USB.
Every change is answered with one line, for example {"fan": 100, "from": "switch"}

Plug the Pico into the laptop or a charger, not into the Pi 5: its power would be counted
as part of the AI's energy.
"""
import sys
import time

import board
import digitalio
import pwmio
import supervisor

PWM_HZ = 1000        # the MOSFET board accepts up to 2500
LOWEST = 40          # percent; below this the fan may not turn, so it is raised to this
KICK_S = 0.5         # full power for a moment, so the fan always starts
DEBOUNCE_S = 0.03    # ignore the switch's contact bounce

fan = pwmio.PWMOut(board.GP15, frequency=PWM_HZ, duty_cycle=0)
led = digitalio.DigitalInOut(board.LED)
led.direction = digitalio.Direction.OUTPUT
switch = digitalio.DigitalInOut(board.GP10)
switch.direction = digitalio.Direction.INPUT
switch.pull = digitalio.Pull.UP

percent = 0
kick_until = None


def duty(p):
    return p * 65535 // 100


def report(source):
    print('{"fan": %d, "from": "%s"}' % (percent, source))


def set_fan(p, source):
    global percent, kick_until
    p = max(0, min(100, p))
    if 0 < p < LOWEST:
        p = LOWEST
    if percent == 0 and 0 < p < 100:
        fan.duty_cycle = duty(100)
        kick_until = time.monotonic() + KICK_S
    elif kick_until is None or p in (0, 100):
        fan.duty_cycle = duty(p)
        kick_until = None
    percent = p
    led.value = p > 0
    report(source)


def command(line):
    words = line.strip().lower().split()
    if not words:
        return
    if words == ["status"]:
        report("status")
    elif len(words) == 2 and words[0] == "fan" and words[1] in ("on", "off"):
        set_fan(100 if words[1] == "on" else 0, "usb")
    elif len(words) == 2 and words[0] == "fan" and words[1].isdigit():
        set_fan(int(words[1]), "usb")
    else:
        print('{"error": "use: fan on, fan off, fan 60, status"}')


closed = not switch.value
changed_at = None
typed = ""
set_fan(100 if closed else 0, "start")

while True:
    now = time.monotonic()
    if kick_until is not None and now >= kick_until:
        kick_until = None
        fan.duty_cycle = duty(percent)

    if (not switch.value) != closed:
        if changed_at is None:
            changed_at = now
        elif now - changed_at >= DEBOUNCE_S:
            closed = not closed
            changed_at = None
            set_fan(100 if closed else 0, "switch")
    else:
        changed_at = None

    while supervisor.runtime.serial_bytes_available:
        c = sys.stdin.read(1)
        if c in "\r\n":
            command(typed)
            typed = ""
        elif len(typed) < 40:
            typed += c
    time.sleep(0.005)
