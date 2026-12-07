# REDline Python SDK

Everything the UI does, from Python. Standard library only, so it installs on air-gapped lab machines.

```sh
pip install ./sdk
```

```python
import redline

rl = redline.Client.login()            # prints a URL; approve in your browser (OAuth device flow)
# or: redline.Client(token="<access token>")

p = rl.create_program("HX-2 Static Fire")
run = rl.upload(p["id"], "fire-03.blf", dbc="hx2.dbc")      # waits for parse + checks
print([c["name"] for c in run["channels"]])

d = rl.data(run["id"], ["MotorStatus.Thrust"], t0=0.5, t1=5)  # min/max downsampled
rl.create_formula(p["id"], "impulse", "integral(MotorStatus.Thrust)", unit="N·s")

plan = rl.create_test_plan(p["id"], "Qualification")
rl.add_test_point(plan["id"], "TP-01", "Nominal burn",
                  limits=[{"channel": "MotorStatus.ChamberPressure", "kind": "max", "hi": 50}])
print(rl.checks(run["id"]))
rl.report(plan["id"], "qual-report.html")

print(rl.ask("Did chamber pressure exceed 50 bar in any run?", program_id=p["id"]))
```

Limit kinds: `min` (lo) · `max` (hi) · `range` (lo, hi) · `rate` (hi, units/s) · `duration` (hi, window_s).
Formula functions: `abs sqrt exp log log10 sin cos tan asin acos atan atan2 min max clip rolling_mean(x, s)
derivative(x) integral(x) ch("odd name")`.

## Instruments (bench, DAQ, range)

`redline.instruments` streams any instrument Python can read into a live run. Still standard library only: each reading
is a function, so pyvisa (SCPI over LAN/USB/GPIB/serial), pymeasure and QCoDeS drivers, nidaqmx, LabJack LJM, MCC uldaq
and pymodbus all work unchanged.

```python
from redline.instruments import poll, blocks, scpi

feed = rl.start_live(program_id, "push", "Avionics bench")
with rl.live_stream(feed["id"], fallback="unsent.jsonl") as s:
    # slow instruments: one timestamp per round; a timed-out instrument skips that round, the rest keep logging
    poll(s, {"psu.voltage [V]": scpi(psu, "MEAS:VOLT?"), "dmm.temp [°C]": lambda: keithley.temperature}, rate_hz=5)
    # DAQ cards: hardware-timed blocks, stamped by the card's sample clock
    blocks(s, lambda: task.read(number_of_samples_per_channel=1000), ["pc.chamber [V]", "lc.thrust [V]"], 10_000)
```

Recorded files: NI `.tdms` (LabVIEW, NI-DAQmx logging, FlexLogger, VeriStand) upload like any other log.
