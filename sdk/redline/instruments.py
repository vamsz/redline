"""Stream bench and range instruments into a REDline live run. Standard library only: a reading is any Python function,
so every driver Python has works unchanged: pyvisa (SCPI over LAN/USB/GPIB/serial), pymeasure, QCoDeS, nidaqmx,
LabJack LJM, MCC uldaq, pymodbus...

    import pyvisa, redline
    from redline.instruments import poll, scpi

    rl = redline.Client.login()
    feed = rl.start_live(program_id, "push", "Avionics bench")
    psu = pyvisa.ResourceManager().open_resource("TCPIP::192.168.1.20::INSTR")
    with rl.live_stream(feed["id"], fallback="unsent.jsonl") as s:
        poll(s, {"psu.voltage [V]": scpi(psu, "MEAS:VOLT?"),
                 "psu.current [A]": scpi(psu, "MEAS:CURR?"),
                 "dmm.temp [°C]": lambda: keithley.temperature,       # pymeasure property
                 "chamber.temp [°C]": chamber.temperature},           # QCoDeS parameter (callable)
             rate_hz=5, duration_s=3600)

Hardware-timed DAQ (NI-DAQmx, LabJack stream, MCC): blocks of samples, timed by the card's own sample clock.

    with nidaqmx.Task() as task, rl.live_stream(feed["id"]) as s:
        task.ai_channels.add_ai_voltage_chan("cDAQ1Mod1/ai0:1")
        task.timing.cfg_samp_clk_timing(10_000, sample_mode=AcquisitionType.CONTINUOUS)
        blocks(s, lambda: task.read(number_of_samples_per_channel=1000), ["pc.chamber [V]", "lc.thrust [V]"], 10_000)

Units go in the name, "name [unit]", as in a CSV header.
"""

import threading
import time
from collections.abc import Callable, Sequence

__all__ = ["poll", "blocks", "scpi"]


def scpi(inst, query: str) -> Callable[[], float]:
    """A reading from an SCPI query on a pyvisa resource (or anything with .query()): scpi(dmm, "MEAS:VOLT:DC?")."""
    return lambda: float(inst.query(query))


def poll(stream, readings: dict[str, Callable[[], float]], rate_hz: float = 1.0, duration_s: float | None = None,
         stop: threading.Event | None = None) -> dict:
    """Read every instrument rate_hz times a second (one timestamp per round) until duration_s or stop is set.
    An instrument that times out or errors skips that round; the others keep logging. Returns counts + last errors."""
    stop = stop or threading.Event()
    period, n = 1.0 / rate_hz, 0
    errors: dict[str, int] = {}
    last_error: dict[str, str] = {}
    start = time.monotonic()
    while not stop.is_set() and (duration_s is None or time.monotonic() - start < duration_s):
        t = time.time_ns()
        for name, read in readings.items():
            try:
                stream.enqueue(name, t, float(read()))
            except Exception as e:  # noqa: BLE001  a dead or busy instrument must not stop the rest of the bench
                errors[name] = errors.get(name, 0) + 1
                last_error[name] = f"{type(e).__name__}: {e}"[:200]
        n += 1
        stop.wait(max(0.0, start + n * period - time.monotonic()))  # fixed schedule: no drift from read time
    return {"rounds": n, "errors": errors, "last_error": last_error}


def blocks(stream, read: Callable[[], Sequence], names: list[str], sample_rate_hz: float,
           duration_s: float | None = None, stop: threading.Event | None = None) -> int:
    """Hardware-timed acquisition: read() returns one block (one sequence per channel, or a flat one for a single
    channel). Sample k is stamped start + k / sample_rate_hz, the card's clock, not the PC's. Ends when read() returns
    an empty block, after duration_s of samples, or when stop is set. Returns the samples written per channel."""
    stop = stop or threading.Event()
    t0, step, k = time.time_ns(), 1e9 / sample_rate_hz, 0
    limit = None if duration_s is None else int(duration_s * sample_rate_hz)
    while not stop.is_set() and (limit is None or k < limit):
        data = read()
        if len(data) and not hasattr(data[0], "__len__"):
            data = [data]  # single channel: a flat block
        if len(data) != len(names):
            raise ValueError(f"read() returned {len(data)} channels, names has {len(names)}")
        n = len(data[0]) if len(data) else 0
        if not n:
            break
        if limit is not None:
            n = min(n, limit - k)
        for i in range(n):
            t = t0 + round((k + i) * step)
            for name, col in zip(names, data, strict=True):
                stream.enqueue(name, t, float(col[i]))
        k += n
    return k
