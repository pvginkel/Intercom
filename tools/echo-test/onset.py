#!/usr/bin/env python3
"""The start of the intercom's mic stream, over many recording starts: where a start-of-call artefact
comes from, and whether a change removes it.

    onset.py run --label L [--reset] [--settle S] [--cycles N] [--on S] [--off S]
                 [--pre CMD]... [--each CMD]... [--post CMD]...
    onset.py analyze <run dir>
    onset.py compare <run dir>...
    onset.py selftest

`run` starts and stops recording N times on the bench intercom through its debug console, with the
mic stream (UDP 5101) and the AFE dump (UDP 5102) on for the whole run, and splits both per
recording. `analyze` measures the first 1.5 s of each recording three times: in the mic stream as
sent, in the AFE's input (the mic, before the AFE) and in the AFE's output, so an artefact shows
whether the mic's own samples carry it or the AFE makes it. See README.md, "The start of the mic
stream: onset".

A run directory holds, per recording k (from 1): rec-k-stream.wav, rec-k-dump-in.wav (the mic left,
the reference right), rec-k-dump-out.wav; and serial.log (the device's lines over the run, as the
bench writes its own log), meta.json and analysis.json.

The dump's two kinds share one frame index, frames since `dump` started, counted only while
recording: an output frame carries the index of the input frame the AFE was at when it fetched it,
so its content is the input's from the AFE's delay D earlier. The firmware drops, at each recording's
start, the output the AFE still held from the previous recording (frames below the recording's first
input frame), so the stream should start at that frame's index in dump-out; its first D frames then
came from input before the recording: the stale chunk.
"""

import argparse
import datetime
import json
import math
import re
import signal
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import numpy as np

import analysis
import capture
from analysis import RATE, read_wav, write_wav
from bench import Console, ConsoleError
from listen import runs

RUNS_ROOT = Path("/work/scratch/onset-runs")
MIC_PORT = 5101
DUMP_PORT = 5102

# The firmware's lines the run and the analysis key on.
# esp-mdm's ApplicationBase::begin_after_initialization(), once a boot is done.
STARTUP_COMPLETE = "Startup complete"
# The ROM's banner, the first line of every boot: a reset, esp_restart() or a panic's reboot.
BOOT_BANNER = "ESP-ROM:"
# I2SRecordingDevice::start(), on `recording on`, and its error when it was recording already.
STARTING_RECORDER = "Starting recorder"
# I2SRecordingDevice::forward_task(): the previous recording's output the AFE held, not sent.
DROPPED_LINE = re.compile(r"Dropped (?:the previous recording's last|the first) (\d+) ms")
WARNING_LINE = re.compile(r"^[WE] \(\d+\) ")
BOOT_TIMEOUT_S = 60
# After an `audio` change, how long a restart has to start for the run to wait it out.
AUDIO_RESTART_WAIT_S = 8
# A faster recording toggle races the read task in the current firmware.
MIN_OFF_S = 0.3

FS = analysis.FULL_SCALE
HEAD = int(1.5 * RATE)  # what each recording's start measures are taken over
STEP_SPAN = int(0.1 * RATE)  # the onset step's mean
ENV_FRAME = int(0.005 * RATE)  # the envelope in analysis.json
DECAY_FRAME = int(0.010 * RATE)
DECAY_DBFS = -36.0
LF_SPAN = int(0.5 * RATE)
LF_HZ = 100.0
POP_WINDOW = int(0.003 * RATE)
POP_DBFS = -12.0
POP_OVER_DB = 20.0  # over the median window peak of the ±POP_CONTEXT around it
POP_CONTEXT = int(0.1 * RATE)
POP_MERGE = int(0.02 * RATE)  # pop windows this close are one pop (its ring)
RING_SPAN = int(0.02 * RATE)
RING_BAND = (1000.0, 2000.0)
STEP2_MEAN = int(0.02 * RATE)
STEP2_MIN = 6000
STEP2_AFTER = int(0.2 * RATE)
STEADY_FRAME = 512
ONSET_SPAN = int(0.2 * RATE)  # the onset is where |x| first reaches half this span's peak
ONSET_MIN_DBFS = -20.0  # a quieter span has no step to time
DELAY_LAGS = (int(-0.1 * RATE), int(0.3 * RATE))
STREAM_PROBE = RATE  # the stream's first second, to find it in dump-out
SIGNALS = ("stream", "in", "out")


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def _interrupt(*_):
    raise KeyboardInterrupt


# --- The run ----------------------------------------------------------------------------------------


class CursorConsole(Console):
    """The console, keeping the log cursor of the last line it wrote."""

    last_cursor = None

    def _call(self, method, path, body=None, params=None, timeout=60):
        answer = super()._call(method, path, body, params, timeout)
        if path in ("/console", "/reset"):
            self.last_cursor = answer.get("cursor")
        return answer


class Session:
    """The run's console calls, each with its time (seconds from t0) and log cursor; what it set up, to
    undo; and the restarts it waited out, after which it sets the endpoint and the dump up again."""

    def __init__(self, console, t0, mic_target, dump_target, settle):
        self.console = console
        self.t0 = t0
        self.mic_target = mic_target
        self.dump_target = dump_target
        self.settle = settle
        self.events = []
        self.active = set()
        self.restarts = []

    def _event(self, line):
        event = {"line": line, "sent": round(time.monotonic() - self.t0, 4), "wall": utc_now()}
        self.events.append(event)
        self.console.last_cursor = None
        return event

    def _done(self, event):
        event["cursor"] = self.console.last_cursor
        event["done"] = round(time.monotonic() - self.t0, 4)

    def call(self, line, expect=None, timeout=15):
        event = self._event(line)
        try:
            event["reply"] = self.console.run(line, expect=expect, timeout=timeout)
        except ConsoleError as error:
            event["error"] = str(error)
            raise
        finally:
            self._done(event)
        return event

    def post(self, line):
        """A console line whose prompt does not come back, such as `restart`."""
        event = self._event(line)
        try:
            self.console._call("POST", "/console", {"line": line})
        finally:
            self._done(event)
        return event

    def reset(self):
        event = self._event("(bench reset)")
        try:
            self.console._call("POST", "/reset", {})
        finally:
            self._done(event)
        self.after_boot(event, "bench reset")

    def after_boot(self, event, why):
        print(f"Waiting for the boot after {why}", flush=True)
        self.console._call(
            "GET",
            "/log",
            params={"since": event["cursor"], "wait": STARTUP_COMPLETE, "timeout": BOOT_TIMEOUT_S},
            timeout=BOOT_TIMEOUT_S + 15,
        )
        self.restarts.append({"after": why, "cursor": event["cursor"], "booted": round(time.monotonic() - self.t0, 3)})
        # A boot clears the endpoint, the dump and recording.
        was = set(self.active)
        self.active.clear()
        time.sleep(self.settle)
        if "endpoint" in was or "dump" in was:
            self.add_targets()

    def command(self, line):
        """A --pre, --each or --post command. `restart`, and an `audio` change that restarts the device,
        are waited out: the boot, the settle, and the endpoint and the dump again."""
        words = line.split()
        if words == ["restart"]:
            self.after_boot(self.post(line), line)
            return
        event = self.call(line)
        if words[0] == "audio" and len(words) >= 3:
            try:
                self.console._call(
                    "GET",
                    "/log",
                    params={"since": event["cursor"], "wait": BOOT_BANNER, "timeout": AUDIO_RESTART_WAIT_S},
                    timeout=AUDIO_RESTART_WAIT_S + 15,
                )
            except ConsoleError as error:
                if " 504 " not in str(error):
                    raise
                return
            self.after_boot(event, line)

    def add_targets(self):
        self.active.add("endpoint")
        self.call(f"endpoint add {self.mic_target}", expect=re.escape(self.mic_target))
        self.active.add("dump")
        self.call(f"dump {self.dump_target}", expect="^Dumping to " + re.escape(self.dump_target))

    def recording(self, on):
        if on:
            self.active.add("recording")
            return self.call("recording on", expect=r"^Recording\b")
        event = self.call("recording off", expect="^Not recording")
        self.active.discard("recording")
        return event

    def state(self):
        for text in self.call("state")["reply"]:
            if text.startswith("{"):
                return json.loads(text)
        raise ConsoleError("state: no JSON in the reply")

    def teardown(self, warnings):
        """Undoes what is set up, each step on its own, so one that fails leaves the rest to run."""
        steps = [
            ("recording", "recording off"),
            ("dump", "dump off"),
            ("endpoint", f"endpoint remove {self.mic_target}"),
        ]
        for key, line in steps:
            if key not in self.active:
                continue
            try:
                self.call(line)
                self.active.discard(key)
            except Exception as error:  # noqa: BLE001 - the rest still has to run
                warnings.append(f"teardown {line!r}: {error}")
                print(f"Teardown {line!r} failed: {error}", file=sys.stderr, flush=True)


def fetch_log(console, since, warnings):
    """The bench log's lines after `since`, paged."""
    lines = []
    while True:
        answer = console._call("GET", "/log", params={"since": since, "limit": 5000})
        if answer.get("truncated"):
            warnings.append(f"the bench log no longer holds every line after cursor {since}: read /work/.bench")
        batch = answer.get("lines") or []
        if not batch:
            return lines
        lines += batch
        since = batch[-1]["cursor"]
        if len(batch) < 5000:
            return lines


def recorded_since_boot(console):
    """Whether the device has recorded since its last boot, by the bench log's last lines; None when
    they do not reach back to that boot."""
    lines = console._call("GET", "/log", params={"limit": 5000}).get("lines") or []
    device = [line["text"] for line in lines if not line.get("marker")]
    boots = [i for i, text in enumerate(device) if BOOT_BANNER in text]
    if not boots:
        return None
    return any(STARTING_RECORDER in text for text in device[boots[-1] :])


def run(args):
    from echo_test import public_host

    host = args.public_host or public_host()
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(args.out) / f"{stamp}-{args.label}"
    mic_target, dump_target = f"{host}:{MIC_PORT}", f"{host}:{DUMP_PORT}"

    console = CursorConsole()
    commands = console.commands()
    missing = {"endpoint", "dump", "recording", "state"} - commands
    if missing:
        sys.exit(f"The firmware's console lacks {', '.join(sorted(missing))}")

    t0 = time.monotonic()
    meta = {
        "label": args.label,
        "kind": "onset",
        "started_utc": stamp,
        "t0_utc": utc_now(),
        "args": {k: v for k, v in vars(args).items() if k != "func"},
        "mic_target": mic_target,
        "dump_target": dump_target,
        "rate": RATE,
        "warnings": [],
    }
    meta["log_cursor_start"] = console.log_cursor()
    meta["recorded_since_boot"] = None if args.reset else recorded_since_boot(console)

    mic_rx = capture.Receiver(capture.bind_udp(MIC_PORT), "mic")
    dump_rx = capture.Receiver(capture.bind_udp(DUMP_PORT), "dump")
    mic_rx.start()
    dump_rx.start()
    session = Session(console, t0, mic_target, dump_target, args.settle)
    cycles = []
    error = None
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        if args.reset:
            session.reset()
        meta["state_before"] = session.state()
        if meta["state_before"].get("recording"):
            meta["warnings"].append("the device was recording before the run: turned it off first")
            session.call("recording off")
            time.sleep(args.off)
        session.add_targets()
        for line in args.pre:
            session.command(line)
        for k in range(args.cycles):
            for line in args.each:
                session.command(line)
            cycle = {}
            cycles.append(cycle)
            cycle["on"] = session.recording(True)
            time.sleep(args.on)
            cycle["off"] = session.recording(False)
            time.sleep(args.off)
            print(f"Recording {k + 1} of {args.cycles} done", flush=True)
        for line in args.post:
            session.command(line)
        meta["state_after"] = session.state()
        meta["ended_by"] = "done"
    except KeyboardInterrupt:
        meta["ended_by"] = "interrupt"
        print("Interrupted: tearing down and saving what was recorded", flush=True)
    except ConsoleError as e:
        meta["ended_by"] = f"error: {e}"
        error = e
    finally:
        try:
            session.teardown(meta["warnings"])
        except KeyboardInterrupt:
            meta["warnings"].append("teardown interrupted")
        time.sleep(0.3)
        mic_rx.stop()
        dump_rx.stop()

    try:
        log_lines = fetch_log(console, meta["log_cursor_start"], meta["warnings"])
    except ConsoleError as e:
        meta["warnings"].append(f"the serial log: {e}")
        log_lines = []
    meta["console"] = session.events
    meta["restarts"] = session.restarts
    meta["senders"] = {"stream": dict(mic_rx.senders), "dump": dict(dump_rx.senders)}
    mic = [(arrival - t0, data) for arrival, data in mic_rx.datagrams]
    dump = [(arrival - t0, data) for arrival, data in dump_rx.datagrams]
    cycles = [c for c in cycles if c.get("on", {}).get("cursor") is not None]
    save_run(run_dir, meta, cycles, mic, dump, log_lines)
    print(f"Saved {run_dir}", flush=True)
    if cycles:
        print(save(run_dir, analyze(run_dir)))
    if error:
        sys.exit(f"Console: {error}")


# --- The run directory -------------------------------------------------------------------------------


def write_serial(path, lines):
    """The bench's own log format: UTC time, cursor, `|` for a device line or `=` for a marker, text."""
    with open(path, "w") as f:
        for line in lines:
            f.write(f"{line['time']} {line['cursor']} {'=' if line.get('marker') else '|'} {line['text']}\n")


def read_serial(path):
    if not path.exists():
        return None
    lines = []
    for raw in path.read_text().splitlines():
        parts = raw.split(" ", 3)
        if len(parts) < 3 or not parts[1].isdigit():
            continue
        lines.append(
            {"time": parts[0], "cursor": int(parts[1]), "marker": parts[2] == "=", "text": parts[3] if len(parts) > 3 else ""}
        )
    return lines


def stream_recording(datagrams):
    """One recording's mic stream: its packets in counter order from 0, each at its own length (the
    first may be short, where the firmware dropped part of a fetch), a missing one as silence of the
    usual length; and the counts. A second counter restart in the window is left out and counted."""
    sessions = []
    top = None
    for _, data in datagrams:
        if len(data) <= 4:
            continue
        counter = int.from_bytes(data[:4], "big")
        if not sessions or (top is not None and top >= 3 and counter < min(3, top)):
            sessions.append([])
            top = None
        sessions[-1].append((counter, data[4:]))
        top = counter if top is None else max(top, counter)
    stats = {"datagrams": len(datagrams), "packets": 0, "extra_sessions": max(0, len(sessions) - 1)}
    if not sessions:
        return np.zeros(0, np.int16), stats
    packets = {}
    duplicates = reordered = 0
    highest = -1
    for counter, payload in sessions[0]:
        if counter in packets:
            duplicates += 1
            continue
        if counter < highest:
            reordered += 1
        highest = max(highest, counter)
        packets[counter] = payload
    sizes = Counter(len(p) for p in packets.values())
    usual = sizes.most_common(1)[0][0]
    missing = [c for c in range(highest + 1) if c not in packets]
    parts = [
        np.frombuffer(packets[c][: len(packets[c]) // 2 * 2], "<i2") if c in packets else np.zeros(usual // 2, np.int16)
        for c in range(highest + 1)
    ]
    stats.update(
        {
            "packets": len(packets),
            "packet_bytes": {str(size): count for size, count in sorted(sizes.items())},
            "first_counter": min(packets),
            "last_counter": highest,
            "missing": len(missing),
            "missing_counters": missing[:50],
            "duplicates": duplicates,
            "reordered": reordered,
        }
    )
    return np.concatenate(parts).astype(np.int16), stats


def save_run(run_dir, meta, cycles, mic, dump, log_lines):
    """Splits the capture per recording by arrival time, each recording's window running from its
    `recording on` to the next one's, and writes the run directory. Times are seconds from the run's
    start, the datagrams' and the cycles' alike."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    write_serial(run_dir / "serial.log", log_lines)
    starts = [c["on"]["sent"] for c in cycles]
    ends = starts[1:] + [math.inf]

    def window(datagrams, start, end):
        return [(t, d) for t, d in datagrams if start <= t < end]

    first = starts[0] if starts else math.inf
    meta["before_first_recording"] = {
        "stream": sum(1 for t, _ in mic if t < first),
        "dump": sum(1 for t, _ in dump if t < first),
    }
    recordings = []
    last_sequence = None
    for k, (cycle, start, end) in enumerate(zip(cycles, starts, ends), 1):
        off = cycle.get("off") or {}
        rec = {
            "rec": k,
            "on_s": start,
            "on_done_s": cycle["on"].get("done"),
            "on_cursor": cycle["on"].get("cursor"),
            "off_s": off.get("sent"),
            "off_cursor": off.get("cursor"),
            "window_end_s": None if math.isinf(end) else end,
        }
        stream, rec["stream"] = stream_recording(window(mic, start, end))
        write_wav(run_dir / f"rec-{k}-stream.wav", stream)
        part = window(dump, start, end)
        if part:
            arrays, stats = capture.reassemble_dump(part)
            inp, out = stats.get("afe_input", {}), stats.get("afe_output", {})
            sequence = stats.get("sequence", {})
            # The datagrams lost between the previous window's last and this one's first; a dump that
            # started again, after a boot, counts from 0.
            between = 0
            if sequence and last_sequence is not None and sequence["first"] > last_sequence:
                between = sequence["first"] - last_sequence - 1
            if sequence:
                last_sequence = sequence["last"]
            rec["dump"] = {
                "datagrams": stats["datagrams"],
                "invalid": stats["invalid"],
                "in_first_frame": inp.get("first_frame"),
                "in_frames": inp.get("frames"),
                "in_missing_frames": inp.get("missing_frames"),
                "out_first_frame": out.get("first_frame"),
                "out_frames": out.get("frames"),
                "out_missing_frames": out.get("missing_frames"),
                "sequence_missing": sequence.get("missing", 0) + between,
                "sequence_out_of_order": sequence.get("out_of_order", 0),
            }
            if "afe_input" in arrays:
                write_wav(run_dir / f"rec-{k}-dump-in.wav", arrays["afe_input"])
            if "afe_output" in arrays:
                write_wav(run_dir / f"rec-{k}-dump-out.wav", arrays["afe_output"][:, 0])
        else:
            rec["dump"] = None
        recordings.append(rec)
    meta["recordings"] = recordings
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2, default=analysis._json_default) + "\n")


# --- The measures -------------------------------------------------------------------------------------


def to_dbfs(amplitude):
    return 20 * math.log10(max(float(amplitude), 1e-9) / FS)


def frame_rms_dbfs(x, frame):
    n = len(x) // frame
    if not n:
        return np.zeros(0)
    rms = np.sqrt(np.mean(np.square(x[: n * frame].reshape(n, frame)), axis=1))
    return 20 * np.log10(np.maximum(rms, 1e-9) / FS)


def band_share(x, lo_hz, hi_hz, demean):
    if len(x) < 2:
        return None
    if demean:
        x = x - x.mean()
    power = np.abs(np.fft.rfft(x)) ** 2
    f = np.fft.rfftfreq(len(x), 1 / RATE)
    total = power.sum()
    return float(power[(f >= lo_hz) & (f < hi_hz)].sum() / total) if total > 0 else None


def find_pops(x):
    """3 ms windows of the first 1.5 s whose peak is above POP_DBFS and POP_OVER_DB over the median
    window peak of the ±100 ms around; windows within 20 ms of each other are one pop. Each at its
    loudest sample, with the 1-2 kHz share of the 20 ms after it (less its mean): from half a window
    past the peak, where a 3 ms pop peaking in its middle ends, so the share is its ring's."""
    head = x[:HEAD]
    n = len(head) // POP_WINDOW
    if not n:
        return []
    peaks = np.abs(head[: n * POP_WINDOW]).reshape(n, POP_WINDOW).max(axis=1)
    context = POP_CONTEXT // POP_WINDOW
    hits = []
    for i in np.flatnonzero(peaks > FS * 10 ** (POP_DBFS / 20)):
        median = np.median(peaks[max(0, i - context) : i + context + 1])
        if peaks[i] >= max(median, 1.0) * 10 ** (POP_OVER_DB / 20):
            hits.append(int(i))
    events = []
    for i in hits:
        if events and (i - events[-1][-1]) * POP_WINDOW <= POP_MERGE:
            events[-1].append(i)
        else:
            events.append([i])
    pops = []
    for event in events:
        lo, hi = event[0] * POP_WINDOW, (event[-1] + 1) * POP_WINDOW
        at = lo + int(np.argmax(np.abs(head[lo:hi])))
        after = at + POP_WINDOW // 2
        ring = band_share(x[after : after + RING_SPAN], *RING_BAND, demean=True)
        pops.append(
            {
                "time_s": round(at / RATE, 4),
                "peak_dbfs": round(to_dbfs(abs(head[at])), 1),
                "ring_1_2k_share": None if ring is None else round(ring, 3),
            }
        )
    return pops


def find_steps(head):
    """Jumps of the 20 ms moving mean by STEP2_MIN or more, at or after 0.2 s: where each 20 ms window's
    mean differs from the one before it, at the loudest such jump of each run, with its size."""
    span = STEP2_MEAN
    if len(head) < 2 * span:
        return []
    c = np.concatenate(([0.0], np.cumsum(head)))
    means = (c[span:] - c[:-span]) / span  # means[n]: of head[n : n + span]
    jump = means[span:] - means[:-span]  # at sample n + span
    at = np.arange(len(jump)) + span
    steps = []
    for s, e in runs((np.abs(jump) >= STEP2_MIN) & (at >= STEP2_AFTER)):
        i = s + int(np.argmax(np.abs(jump[s:e])))
        steps.append({"time_s": round(float(at[i]) / RATE, 4), "size": int(round(jump[i]))})
    return steps


def onset_frame(x):
    head = x[:ONSET_SPAN]
    if not len(head):
        return None
    peak = np.abs(head).max()
    if peak < FS * 10 ** (ONSET_MIN_DBFS / 20):
        return None
    return int(np.argmax(np.abs(head) >= peak / 2))


def signal_metrics(x):
    """The start of one signal, from its first sample: see README.md for each measure."""
    if x is None or len(x) < STEP_SPAN:
        return None
    head = x[:HEAD]
    mean = float(np.mean(head[:STEP_SPAN]))
    peak_at = int(np.argmax(np.abs(head)))
    decay_db = frame_rms_dbfs(head, DECAY_FRAME)
    above = np.flatnonzero(decay_db >= DECAY_DBFS)
    if not len(above):
        decay = 0.0
    elif above[-1] == len(decay_db) - 1:
        decay = None  # still above at the end of the span: over 1.5 s
    else:
        decay = round((above[-1] + 1) * DECAY_FRAME / RATE, 3)
    lf = band_share(x[:LF_SPAN], 0.0, LF_HZ, demean=False)
    tail = frame_rms_dbfs(x[HEAD:], STEADY_FRAME)
    onset = onset_frame(x)
    steps = find_steps(head)
    return {
        "samples": len(x),
        "onset_frame": onset,
        "onset_ms": None if onset is None else round(onset * 1000 / RATE, 2),
        "step_mean": round(mean, 1),
        "step_dbfs": round(to_dbfs(abs(mean)), 2),
        "peak": int(abs(head[peak_at])),
        "peak_dbfs": round(to_dbfs(abs(head[peak_at])), 2),
        "peak_s": round(peak_at / RATE, 4),
        "decay_s": decay,
        "lf_share": None if lf is None else round(lf, 4),
        "pops": find_pops(x),
        "steps": steps,
        "step2": steps[0] if steps else None,
        "steady_dbfs": round(float(np.median(tail)), 1) if len(tail) else None,
        "env5_dbfs": [round(float(v), 1) for v in frame_rms_dbfs(head, ENV_FRAME)],
    }


def on_input_axis(out, out_first, in_first, length):
    """dump-out from the recording's first input frame on, `length` frames; silence where it has none."""
    aligned = np.zeros(max(0, length))
    offset = in_first - out_first
    lo, hi = max(0, offset), min(len(out), offset + length)
    if hi > lo:
        aligned[lo - offset : hi - offset] = out[lo:hi]
    return aligned


def exact_share(out, probe, lag):
    lo, hi = max(0, -lag), min(len(probe), len(out) - lag)
    if hi - lo < len(probe) // 2:
        return 0.0
    return float(np.mean(out[lo + lag : hi + lag] == probe[lo:hi]))


def stream_position(stream, out):
    """Where the stream's first sample sits in dump-out, by content: its offset into dump-out, and the
    share of samples that match exactly there."""
    probe = stream[:STREAM_PROBE]
    if len(probe) < 2 or len(out) < 2 or not np.any(probe):
        return None
    lag, _, corr = analysis.xcorr(np.diff(out), np.diff(probe), -(len(probe) // 2), len(out) - 1)
    best = max((exact_share(out, probe, candidate), -abs(candidate - lag), candidate) for candidate in range(lag - 80, lag + 81))
    return {"offset": best[2], "exact_share": round(best[0], 4), "corr": round(corr, 3)}


def firmware(lines, after, upto):
    """The device's lines with a cursor in (after, upto]: whether the recorder started, what the
    firmware dropped of the previous recording, the warnings and errors."""
    if lines is None or after is None:
        return None
    own = [l for l in lines if not l["marker"] and l["cursor"] > after and (upto is None or l["cursor"] <= upto)]
    dropped = [int(m.group(1)) for m in (DROPPED_LINE.search(l["text"]) for l in own) if m]
    warnings = [l["text"] for l in own if WARNING_LINE.match(l["text"])]
    return {
        "started": any(STARTING_RECORDER in l["text"] for l in own),
        "dropped_ms": sum(dropped) if dropped else None,
        "warning_count": len(warnings),
        "warnings": warnings[:20],
        "boot": any(BOOT_BANNER in l["text"] for l in own),
    }


def booted_between(lines, after, upto):
    if lines is None or after is None or upto is None:
        return None
    return any(
        not l["marker"] and after < l["cursor"] <= upto and (BOOT_BANNER in l["text"] or STARTUP_COMPLETE in l["text"])
        for l in lines
    )


def analyze(run_dir):
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text())
    lines = read_serial(run_dir / "serial.log")
    result = {"run": run_dir.name, "label": meta.get("label"), "recordings": [], "notes": list(meta.get("warnings", []))}
    recs = meta.get("recordings") or []
    if lines is None:
        result["notes"].append("no serial.log: no firmware lines, and restarts unknown")
    previous = meta.get("log_cursor_start")
    for i, rec in enumerate(recs):
        k = rec["rec"]
        following = recs[i + 1]["on_cursor"] if i + 1 < len(recs) else None
        booted = booted_between(lines, previous, rec.get("on_cursor"))
        if booted or (k == 1 and meta.get("args", {}).get("reset")):
            after_restart = True
        elif k == 1:
            known = meta.get("recorded_since_boot")
            after_restart = None if booted is None or known is None else not known
        else:
            after_restart = booted
        previous = rec.get("on_cursor")

        stream = read_wav(run_dir / f"rec-{k}-stream.wav")
        dump_in = read_wav(run_dir / f"rec-{k}-dump-in.wav")
        dump_out = read_wav(run_dir / f"rec-{k}-dump-out.wav")
        dump = rec.get("dump") or {}
        in_first, out_first = dump.get("in_first_frame"), dump.get("out_first_frame")
        mic = dump_in[:, 0] if dump_in is not None and dump_in.ndim == 2 else None
        out_axis = None
        if dump_out is not None and mic is not None and in_first is not None and out_first is not None:
            out_axis = on_input_axis(dump_out, out_first, in_first, out_first + len(dump_out) - in_first)
        signals = {"stream": signal_metrics(stream), "in": signal_metrics(mic), "out": signal_metrics(out_axis)}

        delay = {"xcorr_frames": None, "xcorr_ms": None, "xcorr_corr": None, "onset_frames": None, "onset_ms": None}
        if out_axis is not None and len(mic) > 2:
            lag, _, corr = analysis.xcorr(np.diff(on_input_axis(dump_out, out_first, in_first, len(mic))), np.diff(mic), *DELAY_LAGS)
            delay.update(xcorr_frames=lag, xcorr_ms=round(lag * 1000 / RATE, 2), xcorr_corr=round(corr, 3))
            onsets = [signals[name] and signals[name]["onset_frame"] for name in ("in", "out")]
            if None not in onsets:
                d = onsets[1] - onsets[0]
                delay.update(onset_frames=d, onset_ms=round(d * 1000 / RATE, 2))
        d_frames = delay["xcorr_frames"] if delay["xcorr_frames"] is not None else delay["onset_frames"]

        placement = None
        if stream is not None and dump_out is not None and in_first is not None and out_first is not None:
            found = stream_position(stream, dump_out)
            if found:
                position = out_first + found["offset"] - in_first
                placement = {
                    "offset_in_dump_out": found["offset"],
                    "exact_share": found["exact_share"],
                    "position_frames": position,
                    "position_ms": round(position * 1000 / RATE, 2),
                }
                if d_frames is not None:
                    stale = d_frames - position
                    placement["stale_frames"] = stale
                    placement["stale_ms"] = round(stale * 1000 / RATE, 2)
                    placement["stale_dbfs"] = (
                        round(analysis.dbfs(stream[:stale]), 1) if stale > 0 else None
                    )
                if found["exact_share"] < 0.5:
                    result["notes"].append(f"recording {k}: the stream matches dump-out only {found['exact_share']:.0%}")

        entry = {
            "rec": k,
            "after_restart": after_restart,
            "firmware": firmware(lines, rec.get("on_cursor"), following),
            "stream_packets": rec.get("stream"),
            "dump": rec.get("dump"),
            "signals": signals,
            "afe_delay": delay,
            "stream_in_dump_out": placement,
        }
        entry["key"] = key_numbers(entry)
        result["recordings"].append(entry)
    return result


def key_numbers(entry):
    key = {}
    for name in SIGNALS:
        m = entry["signals"].get(name)
        if not m:
            continue
        pop = m["pops"][0] if m["pops"] else {}
        step2 = m["step2"] or {}
        key.update(
            {
                f"{name}.onset_ms": m["onset_ms"],
                f"{name}.step_dbfs": m["step_dbfs"],
                f"{name}.peak_dbfs": m["peak_dbfs"],
                f"{name}.peak_s": m["peak_s"],
                f"{name}.decay_s": m["decay_s"],
                f"{name}.lf_pct": None if m["lf_share"] is None else round(100 * m["lf_share"], 1),
                f"{name}.pops": len(m["pops"]),
                f"{name}.pop_s": pop.get("time_s"),
                f"{name}.pop_dbfs": pop.get("peak_dbfs"),
                f"{name}.pop_ring_pct": None if pop.get("ring_1_2k_share") is None else round(100 * pop["ring_1_2k_share"], 1),
                f"{name}.step2_s": step2.get("time_s"),
                f"{name}.step2_size": step2.get("size"),
                f"{name}.steady_dbfs": m["steady_dbfs"],
            }
        )
    delay = entry["afe_delay"]
    placement = entry["stream_in_dump_out"] or {}
    fw = entry["firmware"] or {}
    packets = entry["stream_packets"] or {}
    key.update(
        {
            "afe_delay_xcorr_ms": delay["xcorr_ms"],
            "afe_delay_onset_ms": delay["onset_ms"],
            "stream_at_out_ms": placement.get("position_ms"),
            "stale_ms": placement.get("stale_ms"),
            "stale_dbfs": placement.get("stale_dbfs"),
            "stream_missing": packets.get("missing"),
            "fw_dropped_ms": fw.get("dropped_ms"),
            "fw_warnings": fw.get("warning_count"),
        }
    )
    return key


# --- Tables -------------------------------------------------------------------------------------------


def fmt(value, spec):
    if value is None:
        return "-"
    if isinstance(value, float) and math.isinf(value):
        return ">1.5"
    if spec == "k":
        return f"{value / 1000:.1f}k"
    return format(value, spec)


def triple(entry, render):
    return "/".join(render(entry["signals"].get(name)) for name in SIGNALS)


def table(result):
    def per(name, spec):
        return lambda m: "-" if not m else fmt(m[name], spec)

    def peak(m):
        return "-" if not m else f"{m['peak_dbfs']:.1f}@{m['peak_s']:.2f}"

    def decay(m):
        return "-" if not m else (">1.5" if m["decay_s"] is None else f"{m['decay_s']:.2f}")

    def lf(m):
        return "-" if not m or m["lf_share"] is None else f"{100 * m['lf_share']:.0f}"

    def pops(m):
        if not m:
            return "-"
        if not m["pops"]:
            return "0"
        p = m["pops"][0]
        return f"{len(m['pops'])}@{p['time_s']:.3f}"

    def step2(m):
        if not m:
            return "-"
        s = m["step2"]
        return "0" if not s else f"{s['time_s']:.3f}:{s['size'] / 1000:.1f}k"

    columns = [
        ("rec", lambda e: str(e["rec"])),
        ("rst", lambda e: {True: "yes", False: "", None: "?"}[e["after_restart"]]),
        ("drop", lambda e: fmt((e["firmware"] or {}).get("dropped_ms"), "d")),
        ("onset ms", lambda e: triple(e, per("onset_ms", ".1f"))),
        ("step dBFS", lambda e: triple(e, per("step_dbfs", ".1f"))),
        ("peak dBFS@s", lambda e: triple(e, peak)),
        ("decay s", lambda e: triple(e, decay)),
        ("LF%", lambda e: triple(e, lf)),
        ("pops n@s", lambda e: triple(e, pops)),
        ("step2 s:size", lambda e: triple(e, step2)),
        ("steady", lambda e: triple(e, per("steady_dbfs", ".0f"))),
        ("D xc/on ms", lambda e: f"{fmt(e['afe_delay']['xcorr_ms'], '.1f')}/{fmt(e['afe_delay']['onset_ms'], '.1f')}"),
        ("st@out", lambda e: fmt((e["stream_in_dump_out"] or {}).get("position_ms"), ".1f")),
        (
            "stale ms(dBFS)",
            lambda e: f"{fmt((e['stream_in_dump_out'] or {}).get('stale_ms'), '.1f')}"
            f"({fmt((e['stream_in_dump_out'] or {}).get('stale_dbfs'), '.0f')})",
        ),
        ("miss", lambda e: fmt((e["stream_packets"] or {}).get("missing"), "d")),
    ]
    rows = [[name for name, _ in columns]] + [[render(e) for _, render in columns] for e in result["recordings"]]
    widths = [max(len(row[i]) for row in rows) for i in range(len(columns))]
    lines = [f"{result['run']}  (cells stream/in/out: the mic stream, the AFE's input mic, its output)"]
    for row in rows:
        lines.append("  ".join(cell.rjust(width) for cell, width in zip(row, widths)))
    for note in result["notes"]:
        lines.append(f"note: {note}")
    return "\n".join(lines)


COMPARE_ROWS = [
    ("onset_ms", "onset ms", ".1f"),
    ("step_dbfs", "step dBFS", ".1f"),
    ("peak_dbfs", "peak dBFS", ".1f"),
    ("peak_s", "peak at s", ".3f"),
    ("decay_s", "decay s", ".2f"),
    ("lf_pct", "LF <100 Hz %", ".0f"),
    ("pops", "pops", ".0f"),
    ("pop_s", "1st pop at s", ".3f"),
    ("pop_dbfs", "1st pop dBFS", ".1f"),
    ("pop_ring_pct", "1st pop 1-2 kHz %", ".0f"),
    ("step2_s", "step2 at s", ".3f"),
    ("step2_size", "step2 size", "k"),
    ("steady_dbfs", "steady dBFS", ".1f"),
]
COMPARE_RUN_ROWS = [
    ("afe_delay_xcorr_ms", "AFE delay xcorr ms", ".1f"),
    ("afe_delay_onset_ms", "AFE delay onset ms", ".1f"),
    ("stream_at_out_ms", "stream at dump-out ms", ".1f"),
    ("stale_ms", "stale chunk ms", ".1f"),
    ("stale_dbfs", "stale chunk dBFS", ".0f"),
    ("stream_missing", "stream packets missing", ".0f"),
    ("fw_dropped_ms", "firmware dropped ms", ".0f"),
    ("fw_warnings", "firmware warnings", ".0f"),
]


def summarize(values, key, spec):
    """The median and the range; a decay that never came counts as over 1.5 s; [n/m] when only n of
    the m recordings have the number."""
    total = len(values)
    if key.endswith("decay_s"):
        values = [math.inf if v is None else v for v in values]
    values = [v for v in values if v is not None]
    if not values:
        return "-"
    median, lo, hi = float(np.median(values)), min(values), max(values)
    text = fmt(median, spec)
    if fmt(lo, spec) != fmt(hi, spec):
        text += f" ({fmt(lo, spec)}..{fmt(hi, spec)})"
    if len(values) < total:
        text += f" [{len(values)}/{total}]"
    return text


def compare(results):
    out = []
    for result in results:
        recs = result["recordings"]
        groups = [
            ("first after restart", [r for r in recs if r["after_restart"] is True]),
            ("later", [r for r in recs if r["after_restart"] is False]),
            ("unknown", [r for r in recs if r["after_restart"] is None]),
        ]
        groups = [(name, group) for name, group in groups if group]
        out.append(f"{result['run']}  ({', '.join(f'{len(g)} {n}' for n, g in groups) or 'no recordings'})")
        rows = []
        for key, label, spec in COMPARE_ROWS:
            for name in SIGNALS:
                rows.append((f"{name}.{key}", f"{label} {name}", spec))
        rows += COMPARE_RUN_ROWS
        cells = [[summarize([r["key"].get(key) for r in g], key, spec) for _, g in groups] for key, _, spec in rows]
        width = max([len(n) for n, _ in groups] + [len(c) for row in cells for c in row]) + 2
        out.append(f"  {'':26}" + "".join(f"{n:>{width}}" for n, _ in groups))
        for (key, label, _), row in zip(rows, cells):
            if all(c == "-" for c in row):
                continue
            out.append(f"  {label:26}" + "".join(f"{c:>{width}}" for c in row))
        out.append("")
    return "\n".join(out).rstrip()


def save(run_dir, result):
    (Path(run_dir) / "analysis.json").write_text(json.dumps(result, indent=2, default=analysis._json_default) + "\n")
    return table(result)


def load_result(run_dir, reanalyze=False):
    path = Path(run_dir) / "analysis.json"
    if path.exists() and not reanalyze:
        return json.loads(path.read_text())
    result = analyze(run_dir)
    save(run_dir, result)
    return result


# --- The selftest -------------------------------------------------------------------------------------

# A modelled device: three recordings of 93 feed chunks of 512 frames. The mic's own samples carry a
# thump (a step to THUMP, held to 0.1 s, then decaying), pops with a 1.5 kHz ring, and on the first
# recording a second step; the AFE scales by AFE_DB and delays by AFE_DELAY, and makes a pop of its
# own in recording 3. It holds back one chunk, which the next recording fetches first and drops; the
# stream of recording 3 starts STREAM_SKIP[2] frames late, its first packet short.
CHUNK = 512
CHUNKS = 93
FRAMES = CHUNK * CHUNKS
AFE_DELAY = 608
AFE_DB = -2.0
NOISE_DBFS = -60.0
THUMP, THUMP_AT, THUMP_RISE, THUMP_HOLD, THUMP_TAU = -24000.0, 0.001, 0.005, 0.1, 0.052
STEP2, STEP2_AT, STEP2_HOLD, STEP2_TAU = -22900.0, 0.41, 0.06, 0.05
POP_PEAK, RING, RING_HZ, RING_TAU = 30000.0, 12000.0, 1500.0, 0.008
PLAN = [
    {"step2": True, "mic_pops": [0.80], "afe_pops": [], "skip": 0},
    {"step2": False, "mic_pops": [0.24], "afe_pops": [], "skip": 0},
    {"step2": False, "mic_pops": [], "afe_pops": [0.75], "skip": 160},
]


def _pop(t, at):
    x = np.zeros_like(t)
    width = 0.003
    on = (t >= at) & (t < at + width)
    x[on] = POP_PEAK * np.sin(np.pi * (t[on] - at) / width)
    after = t >= at + width
    u = t[after] - at - width
    x[after] += RING * np.sin(2 * np.pi * RING_HZ * u) * np.exp(-u / RING_TAU)
    return x


def _mic(plan, rng):
    t = np.arange(FRAMES) / RATE
    x = rng.standard_normal(FRAMES) * FS * 10 ** (NOISE_DBFS / 20)
    rise = np.clip((t - THUMP_AT) / THUMP_RISE, 0, 1)
    x += THUMP * np.where(t < THUMP_HOLD, rise, np.exp(-(t - THUMP_HOLD) / THUMP_TAU))
    if plan["step2"]:
        u = t - STEP2_AT
        rise = np.clip(u / 0.001, 0, 1)
        x += STEP2 * np.where(u < STEP2_HOLD, rise, np.exp(-(u - STEP2_HOLD) / STEP2_TAU))
    for at in plan["mic_pops"]:
        x += _pop(t, at)
    return x


def make_synthetic(run_dir, seed=3):
    rng = np.random.default_rng(seed)
    gain = 10 ** (AFE_DB / 20)
    mic_all = np.concatenate([_mic(plan, rng) for plan in PLAN])
    ref_all = rng.standard_normal(len(mic_all)) * 30
    afe = np.zeros(len(mic_all))
    afe[AFE_DELAY:] = gain * mic_all[:-AFE_DELAY]
    t = np.arange(FRAMES) / RATE
    for k, plan in enumerate(PLAN):
        for at in plan["afe_pops"]:
            afe[k * FRAMES : (k + 1) * FRAMES] += _pop(t, at)
    mic_all = np.clip(np.round(mic_all), -32768, 32767).astype(np.int16)
    afe = np.clip(np.round(afe), -32768, 32767).astype(np.int16)
    ref_all = np.round(ref_all).astype(np.int16)

    mic_datagrams, dump_datagrams, cycles = [], [], []
    sequence = 0
    lines = [
        {"cursor": 100, "time": "2026-12-04T10:00:00.000Z", "text": "reset", "marker": True},
        {"cursor": 101, "time": "2026-12-04T10:00:00.100Z", "text": "ESP-ROM:esp32s3-20210327"},
        {"cursor": 120, "time": "2026-12-04T10:00:04.000Z", "text": "I (4000) ApplicationBase: Startup complete"},
    ]

    def dump_datagram(kind, first_frame, samples, arrival):
        nonlocal sequence
        header = capture.DUMP_HEADER.pack(capture.DUMP_MAGIC, sequence, first_frame, kind, samples.shape[1], 0)
        sequence += 1
        dump_datagrams.append((arrival, header + samples.astype("<i2").tobytes()))

    for k, plan in enumerate(PLAN):
        on = 10.0 + 5.0 * k
        first = k * FRAMES
        start = first + plan["skip"]
        on_cursor, off_cursor = 130 + 20 * k, 140 + 20 * k
        cycles.append(
            {
                "on": {"line": "recording on", "sent": on, "done": on + 0.1, "cursor": on_cursor},
                "off": {"line": "recording off", "sent": on + 3.0, "done": on + 3.1, "cursor": off_cursor},
            }
        )
        lines.append({"cursor": on_cursor, "time": "-", "text": "console: recording on", "marker": True})
        lines.append({"cursor": on_cursor + 1, "time": "-", "text": "I (9000) I2SRecordingDevice: Starting recorder"})
        if k:
            lines.append(
                {
                    "cursor": on_cursor + 2,
                    "time": "-",
                    "text": "I (9040) I2SRecordingDevice: Dropped the previous recording's last 32 ms, which the AFE held",
                }
            )
        if k == 2:
            lines.append({"cursor": on_cursor + 3, "time": "-", "text": "W (9100) AFE: synthetic warning"})
        lines.append({"cursor": off_cursor, "time": "-", "text": "console: recording off", "marker": True})
        lines.append({"cursor": off_cursor + 1, "time": "-", "text": "I (12000) I2SRecordingDevice: Stopping recorder"})

        stream_packets = []
        for j in range(CHUNKS):
            arrival = on + 0.05 + (j + 1) * 0.032
            fed = first + j * CHUNK
            inp = np.stack([mic_all[fed : fed + CHUNK], ref_all[fed : fed + CHUNK]], axis=1)
            for lo in (0, 364):
                hi = min(CHUNK, lo + 364)
                if not (k == 1 and j == 78 and lo == 0):  # one lost on the network
                    dump_datagram(0, fed + lo, inp[lo:hi], arrival + 0.002)
                else:
                    sequence += 1
            fetched = fed - CHUNK  # the AFE holds one chunk back
            if fetched < 0:
                continue
            dump_datagram(1, fetched, afe[fetched : fetched + CHUNK, None], arrival + 0.003)
            if fetched + CHUNK <= start:
                continue  # the previous recording's tail, dropped
            lo = max(fetched, start)
            stream_packets.append((arrival + 0.004, afe[lo : fetched + CHUNK]))
        for counter, (arrival, samples) in enumerate(stream_packets):
            if k == 2 and counter == 50:
                continue  # lost
            mic_datagrams.append((arrival, counter.to_bytes(4, "big") + samples.astype("<i2").tobytes()))
        if k == 2:
            # Counters 22 and 23 swapped on the way (the AFE's pop is in 23).
            i = next(n for n, (arrival, d) in enumerate(mic_datagrams) if arrival > on and d[:4] == (22).to_bytes(4, "big"))
            mic_datagrams[i], mic_datagrams[i + 1] = mic_datagrams[i + 1], mic_datagrams[i]

    meta = {
        "label": "synthetic",
        "kind": "onset",
        "args": {"reset": True},
        "rate": RATE,
        "log_cursor_start": 99,
        "recorded_since_boot": None,
        "warnings": [],
    }
    save_run(run_dir, meta, cycles, mic_datagrams, sorted(dump_datagrams, key=lambda d: d[0]), lines)


def _expected():
    """The planted numbers, per recording and signal, from the model's parameters."""
    gain = 10 ** (AFE_DB / 20)
    level36 = FS * 10 ** (DECAY_DBFS / 20)
    expected = []
    for plan in PLAN:
        shift = {"in": 0, "out": AFE_DELAY, "stream": AFE_DELAY - plan["skip"]}
        scale = {"in": 1.0, "out": gain, "stream": gain}
        rec = {}
        for name in SIGNALS:
            s, g = shift[name] / RATE, scale[name]
            ends = [s + THUMP_HOLD + THUMP_TAU * math.log(abs(THUMP) * g / level36)]
            if plan["step2"]:
                ends.append(s + STEP2_AT + STEP2_HOLD + STEP2_TAU * math.log(abs(STEP2) * g / level36))
            pops = [s + at for at in plan["mic_pops"]]
            ends += [s + at + 0.003 + RING_TAU * math.log(RING * g / level36) for at in plan["mic_pops"]]
            if name != "in":
                # Planted in the AFE's output, on dump-out's axis: the stream starts `skip` later.
                at_out = [at - (plan["skip"] / RATE if name == "stream" else 0) for at in plan["afe_pops"]]
                pops += at_out
                ends += [at + 0.003 + RING_TAU * math.log(RING / level36) for at in at_out]
            held = THUMP_HOLD - s - THUMP_AT - THUMP_RISE / 2
            rec[name] = {
                "step_dbfs": to_dbfs(abs(THUMP) * g * held / THUMP_HOLD),
                "decay_s": max(ends),
                "pops": [p + 0.0015 for p in pops],  # the half-sine's peak
                "step2": (s + STEP2_AT, STEP2 * g) if plan["step2"] else None,
                "steady_dbfs": NOISE_DBFS + (0 if name == "in" else AFE_DB),
            }
        rec["stream_at_out"] = plan["skip"]
        rec["stale_ms"] = (AFE_DELAY - plan["skip"]) * 1000 / RATE
        expected.append(rec)
    return expected


def selftest():
    with tempfile.TemporaryDirectory() as tmp:
        run_dir = Path(tmp) / "synthetic"
        make_synthetic(run_dir)
        result = analyze(run_dir)
        print(save(run_dir, result))
        print()
        print(compare([load_result(run_dir)]))
    print()
    ok = True

    def check(good, what):
        nonlocal ok
        ok &= bool(good)
        print(f"{'ok  ' if good else 'FAIL'} {what}")

    recs = result["recordings"]
    check(len(recs) == 3, f"3 recordings (got {len(recs)})")
    check([r["after_restart"] for r in recs] == [True, False, False], "first after restart: 1 only")
    check([r["firmware"]["dropped_ms"] for r in recs] == [None, 32, 32], "the firmware's dropped ms: -, 32, 32")
    check([r["firmware"]["warning_count"] for r in recs] == [0, 0, 1], "the firmware's warnings: 0, 0, 1")
    check([r["dump"]["in_first_frame"] for r in recs] == [0, FRAMES, 2 * FRAMES], "dump-in's first frames")
    check([r["dump"]["out_first_frame"] for r in recs] == [0, FRAMES - CHUNK, 2 * FRAMES - CHUNK], "dump-out's first frames, the held chunk")
    check(recs[1]["dump"]["sequence_missing"] == 1, "a lost dump datagram in recording 2")
    p = recs[2]["stream_packets"]
    check(p["missing"] == 1 and p["reordered"] >= 1, f"recording 3's stream: 1 missing, reordered ({p['missing']}, {p['reordered']})")
    check(p["packet_bytes"].get(str((CHUNK - PLAN[2]["skip"]) * 2)) == 1, "recording 3's short first packet")
    for rec, want in zip(recs, _expected()):
        k = rec["rec"]
        delay = rec["afe_delay"]
        check(abs(delay["xcorr_frames"] - AFE_DELAY) <= 1, f"{k}: AFE delay by xcorr {delay['xcorr_frames']} (planted {AFE_DELAY})")
        check(abs(delay["onset_frames"] - AFE_DELAY) <= 8, f"{k}: AFE delay by onset {delay['onset_frames']} (planted {AFE_DELAY})")
        place = rec["stream_in_dump_out"]
        check(
            place["position_frames"] == want["stream_at_out"] and place["exact_share"] > 0.95,
            f"{k}: the stream at dump-out frame {place['position_frames']} of the recording, {place['exact_share']:.0%} exact "
            f"(planted {want['stream_at_out']})",
        )
        check(abs(place["stale_ms"] - want["stale_ms"]) < 0.1, f"{k}: stale chunk {place['stale_ms']} ms (planted {want['stale_ms']})")
        if k == 1:
            check(place["stale_dbfs"] < -90, f"1: the stale chunk is the fresh AFE's silence ({place['stale_dbfs']} dBFS)")
        else:
            check(
                abs(place["stale_dbfs"] - (NOISE_DBFS + AFE_DB)) < 2,
                f"{k}: the stale chunk is the previous recording's tail ({place['stale_dbfs']} dBFS)",
            )
        for name in SIGNALS:
            m, w = rec["signals"][name], want[name]
            what = f"{k} {name}:"
            check(abs(m["step_dbfs"] - w["step_dbfs"]) < 0.3, f"{what} step {m['step_dbfs']} dBFS (planted {w['step_dbfs']:.2f})")
            check(
                m["decay_s"] is not None and abs(m["decay_s"] - w["decay_s"]) <= 0.02,
                f"{what} decay {m['decay_s']} s (planted {w['decay_s']:.3f})",
            )
            check(m["lf_share"] > 0.8, f"{what} LF share {m['lf_share']}")
            got = [pop["time_s"] for pop in m["pops"]]
            check(
                len(got) == len(w["pops"]) and all(abs(a - b) <= 0.002 for a, b in zip(got, w["pops"])),
                f"{what} pops at {got} (planted {[round(x, 4) for x in w['pops']]})",
            )
            rings = [pop["ring_1_2k_share"] for pop in m["pops"]]
            check(all(r > 0.9 for r in rings), f"{what} the pops ring at 1-2 kHz ({rings})")
            if w["step2"]:
                s = m["step2"]
                check(
                    s is not None and abs(s["time_s"] - w["step2"][0]) <= 0.005 and abs(s["size"] / w["step2"][1] - 1) < 0.06,
                    f"{what} second step {s} (planted at {w['step2'][0]:.3f} s, {w['step2'][1]:.0f})",
                )
            else:
                check(m["step2"] is None, f"{what} no second step ({m['step2']})")
            check(abs(m["steady_dbfs"] - w["steady_dbfs"]) <= 0.5, f"{what} steady {m['steady_dbfs']} dBFS (planted {w['steady_dbfs']})")
    print("selftest passed" if ok else "selftest FAILED")
    return ok


# --- The command line ---------------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="record the start of N recordings: mic stream, AFE dump and serial log")
    p.add_argument("--label", required=True, help="the run's name, in its directory")
    p.add_argument("--reset", action="store_true", help="reset the board first and wait for its boot")
    p.add_argument("--settle", type=float, default=5.0, help="seconds after a boot before going on (5)")
    p.add_argument("--cycles", type=int, default=10, help="the number of recordings (10)")
    p.add_argument("--on", type=float, default=3.0, help="seconds each recording lasts (3)")
    p.add_argument("--off", type=float, default=2.0, help=f"seconds between recordings (2; {MIN_OFF_S} at least)")
    p.add_argument("--pre", action="append", default=[], metavar="CMD", help="a console command before the first recording; repeatable")
    p.add_argument("--each", action="append", default=[], metavar="CMD", help="a console command before each recording; repeatable")
    p.add_argument("--post", action="append", default=[], metavar="CMD", help="a console command after the last recording; repeatable")
    p.add_argument("--public-host", help="the address the intercom sends to (<env-id>.home, resolved)")
    p.add_argument("--out", default=str(RUNS_ROOT), help=f"where run directories go ({RUNS_ROOT})")

    p = sub.add_parser("analyze", help="analyse a run directory again")
    p.add_argument("dir")

    p = sub.add_parser("compare", help="per run, the median and range of each number, first after a restart and later")
    p.add_argument("dirs", nargs="+")
    p.add_argument("--reanalyze", action="store_true", help="analyse each again rather than read analysis.json")

    sub.add_parser("selftest", help="check the split and the analysis against a synthetic run")

    args = parser.parse_args()
    if args.command == "run":
        if args.off < MIN_OFF_S:
            parser.error(f"--off is {MIN_OFF_S} s at least: a faster toggle races the firmware's read task")
        if args.cycles < 1 or args.on <= 0:
            parser.error("--cycles and --on must be positive")
        try:
            run(args)
        except ConsoleError as error:
            sys.exit(f"Console: {error}")
    elif args.command == "analyze":
        print(save(args.dir, analyze(args.dir)))
    elif args.command == "compare":
        print(compare([load_result(d, args.reanalyze) for d in args.dirs]))
    elif args.command == "selftest":
        sys.exit(0 if selftest() else 1)


if __name__ == "__main__":
    main()
