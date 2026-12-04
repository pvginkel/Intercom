#!/usr/bin/env python3
"""The start of the intercom's mic stream, over many recording starts: where a start-of-call artefact
comes from, and whether a change removes it.

    onset.py run --label L [--reset] [--settle S] [--cycles N] [--on S] [--off S]
                 [--pre CMD]... [--each CMD]... [--post CMD]...
    onset.py analyze <run dir>
    onset.py compare <run dir>...
    onset.py session --label L [--calls 6] [--max-hours 8] [--first-click off] [--settle S]
    onset.py analyze-session <session dir>
    onset.py selftest

`run` starts and stops recording N times on the bench intercom through its debug console, with the
mic stream (UDP 5101) and the AFE dump (UDP 5102) on for the whole run, and splits both per
recording. `analyze` measures the first 1.5 s of each recording three times: in the mic stream as
sent, in the AFE's input (the mic, before the AFE) and in the AFE's output, so an artefact shows
whether the mic's own samples carry it or the AFE makes it. See README.md, "The start of the mic
stream: onset".

`session` leaves the recordings to real calls, which IntercomServer starts and stops: it follows the
serial log for the recorder's start and stop, saves each call as it ends, and switches the click
blanker between calls. `analyze-session` measures each call's button release, pops and opening
speech. See README.md, "Real calls: onset session".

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
import os
import re
import signal
import sys
import tempfile
import time
import traceback
from collections import Counter, deque
from pathlib import Path

import numpy as np

import analysis
import capture
from analysis import RATE, read_wav, write_wav
from bench import PROMPT, Console, ConsoleError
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


class Clock:
    """The time the run and the session go by; the selftest's session runs on a virtual one."""

    monotonic = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)
    time = staticmethod(time.time)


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

    def __init__(self, console, t0, mic_target, dump_target, settle, clock=Clock):
        self.console = console
        self.t0 = t0
        self.mic_target = mic_target
        self.dump_target = dump_target
        self.settle = settle
        self.clock = clock
        self.events = []
        self.active = set()
        self.restarts = []

    def _event(self, line):
        event = {"line": line, "sent": round(self.clock.monotonic() - self.t0, 4), "wall": utc_now()}
        self.events.append(event)
        self.console.last_cursor = None
        return event

    def _done(self, event):
        event["cursor"] = self.console.last_cursor
        event["done"] = round(self.clock.monotonic() - self.t0, 4)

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
        rec["dump"], sequence = write_dump(run_dir, f"rec-{k}", window(dump, start, end))
        if sequence:
            # The datagrams lost between the previous window's last and this one's first; a dump that
            # started again, after a boot, counts from 0.
            if last_sequence is not None and sequence["first"] > last_sequence:
                rec["dump"]["sequence_missing"] += sequence["first"] - last_sequence - 1
            last_sequence = sequence["last"]
        recordings.append(rec)
    meta["recordings"] = recordings
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2, default=analysis._json_default) + "\n")


def write_dump(run_dir, stem, part):
    """One window's dump datagrams as <stem>-dump-in.wav (mic, reference) and <stem>-dump-out.wav; its
    first frames and counts, None without datagrams, and its sequence range."""
    if not part:
        return None, {}
    arrays, stats = capture.reassemble_dump(part)
    inp, out = stats.get("afe_input", {}), stats.get("afe_output", {})
    sequence = stats.get("sequence", {})
    if "afe_input" in arrays:
        write_wav(Path(run_dir) / f"{stem}-dump-in.wav", arrays["afe_input"])
    if "afe_output" in arrays:
        write_wav(Path(run_dir) / f"{stem}-dump-out.wav", arrays["afe_output"][:, 0])
    counts = {
        "datagrams": stats["datagrams"],
        "invalid": stats["invalid"],
        "in_first_frame": inp.get("first_frame"),
        "in_frames": inp.get("frames"),
        "in_missing_frames": inp.get("missing_frames"),
        "out_first_frame": out.get("first_frame"),
        "out_frames": out.get("frames"),
        "out_missing_frames": out.get("missing_frames"),
        "sequence_missing": sequence.get("missing", 0),
        "sequence_out_of_order": sequence.get("out_of_order", 0),
    }
    return counts, sequence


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


def find_pops(x, span=HEAD):
    """3 ms windows of the first 1.5 s (span) whose peak is above POP_DBFS and POP_OVER_DB over the
    median window peak of the ±100 ms around; windows within 20 ms of each other are one pop. Each at
    its loudest sample, with the 1-2 kHz share of the 20 ms after it (less its mean): from half a window
    past the peak, where a 3 ms pop peaking in its middle ends, so the share is its ring's."""
    head = x[:span]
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


# --- The session: real calls, followed in the serial log ----------------------------------------------

# I2SRecordingDevice's lines the session keys on. The console's prompt can share a device's line, so
# each is searched for rather than anchored; the E lines of a start or a stop that did nothing do not
# match.
START_LINE = re.compile(r"I2SRecordingDevice: Starting recorder\s*$")
STOP_LINE = re.compile(r"I2SRecordingDevice: Stopping recorder\s*$")
RECORDING_STARTS_LINE = re.compile(r"Recording starts at mic frame (\d+); the block ended (-?\d+) us before its read returned")
# main/ClickBlanker.h: frames count from the recording's first frame, which is the stream's first
# sample, B exclusive; P is whole dB, -96 for silence; the reason "short press" or "blanking off".
RELEASED_LINE = re.compile(
    r"Button released at frame (-?\d+) of the recording, held (\d+) ms: "
    r"(?:blanked frames (-?\d+)-(-?\d+)|not blanked \((.*)\)), peak (\S+) dBFS"
)
PRESSED_LINE = re.compile(r"Button pressed at frame (-?\d+) of the recording: not blanked, peak (\S+) dBFS")
# The line after a blanked release's, of the click its button makes before the contact opens: C is the
# first frame of the pre-click's 1 ms bucket, A-B what was blanked, B exclusive; P is the bucket's peak
# step in dBFS, R how far it is over the window's median bucket, whole dB. With none found, P and R are
# the window's largest bucket's.
PRE_CLICK_LINE = re.compile(
    r"Button release's pre-click at frame (-?\d+) of the recording: blanked frames (-?\d+)-(-?\d+), "
    r"peak (\S+) dBFS, (\S+) dB over the window"
)
NO_PRE_CLICK_LINE = re.compile(r"Button release's pre-click: none found, the window's peak (\S+) dBFS, (\S+) dB over its median")
# DebugConsole's answers when the app cannot take a command now.
CONSOLE_REFUSED = re.compile(r"has not started yet|queue is full|did not answer within|The console failed")
CLICK_WORD = re.compile(r"\b(on|off)\b", re.IGNORECASE)

CALL_MIN_S = 1.5  # a shorter recording is a mis-press, not a call
QUIET_S = 1.0  # a call ends this long after its Stopping recorder, once the datagrams stopped as long
CLOSE_CAP_S = 10.0  # ... or this long after it, whatever still arrives
WINDOW_MARGIN_S = 1.0  # a call's datagrams from this long before its Starting recorder's bench time
POLL_S = 0.5
RETRY_S = 10.0  # a console step that failed is tried again after this
CONTEXT_S = 10.0  # call-k-serial.log starts this long before the Starting recorder
GRACE_S = 600.0  # past --max-hours, a call in progress gets this long to end
KEEP_S = 3.0  # between calls, the datagrams kept, for a call whose start line the poll has yet to see


def line_unix(line):
    return datetime.datetime.fromisoformat(line["time"].replace("Z", "+00:00")).timestamp()


def click_state(reply):
    """`on` or `off`, the last such word in the console's reply; None without one."""
    words = [m.group(1).lower() for text in reply or [] for m in CLICK_WORD.finditer(text)]
    return words[-1] if words else None


def parse_peak(text):
    try:
        return float(text)
    except ValueError:
        return None


def parse_call_lines(lines, start_cursor):
    """The firmware's lines of one recording, from its Starting recorder on: where it started, what was
    dropped, and the button's presses and releases. The release that opens the call is the first one
    before any press (the long press started the recording, so its press came before); the presses
    and releases after it are the hang-up's. A pre-click's line goes with the release before it, and
    the call's `pre_click` is the opening release's: None without a line, as with the blanker off."""
    own = [l for l in lines or [] if not l.get("marker") and l["cursor"] >= start_cursor]
    result = {
        "recording_starts": None,
        "dropped_ms": None,
        "release": None,
        "pre_click": None,
        "hang_up": None,
        "buttons": [],
        "warnings": [],
        "boot": False,
    }
    dropped = []

    def pre_click(record):
        last = result["buttons"][-1] if result["buttons"] else None
        if last and last["kind"] == "release":
            last["pre_click"] = record

    for line in own:
        text = line["text"]
        if text.startswith(PROMPT):
            text = text[len(PROMPT) :]
        if m := RECORDING_STARTS_LINE.search(text):
            if result["recording_starts"] is None:
                result["recording_starts"] = {"mic_frame": int(m.group(1)), "lateness_us": int(m.group(2))}
        elif m := DROPPED_LINE.search(text):
            dropped.append(int(m.group(1)))
        elif m := RELEASED_LINE.search(text):
            frame = int(m.group(1))
            result["buttons"].append(
                {
                    "kind": "release",
                    "frame": frame,
                    "ms": round(frame * 1000 / RATE, 1),
                    "held_ms": int(m.group(2)),
                    "blanked": None if m.group(3) is None else [int(m.group(3)), int(m.group(4))],
                    "reason": m.group(5),
                    "peak_dbfs": parse_peak(m.group(6)),
                    "cursor": line["cursor"],
                }
            )
        elif m := PRESSED_LINE.search(text):
            frame = int(m.group(1))
            result["buttons"].append(
                {"kind": "press", "frame": frame, "ms": round(frame * 1000 / RATE, 1), "peak_dbfs": parse_peak(m.group(2)), "cursor": line["cursor"]}
            )
        elif m := PRE_CLICK_LINE.search(text):
            frame = int(m.group(1))
            pre_click(
                {
                    "found": True,
                    "frame": frame,
                    "ms": round(frame * 1000 / RATE, 1),
                    "blanked": [int(m.group(2)), int(m.group(3))],
                    "peak_dbfs": parse_peak(m.group(4)),
                    "over_db": parse_peak(m.group(5)),
                }
            )
        elif m := NO_PRE_CLICK_LINE.search(text):
            pre_click({"found": False, "peak_dbfs": parse_peak(m.group(1)), "over_db": parse_peak(m.group(2))})
        elif BOOT_BANNER in text:
            result["boot"] = True
        if WARNING_LINE.match(text):
            result["warnings"].append(text)
    result["dropped_ms"] = sum(dropped) if dropped else None
    buttons = result["buttons"]
    first_press = next((i for i, b in enumerate(buttons) if b["kind"] == "press"), len(buttons))
    result["release"] = next((b for b in buttons[:first_press] if b["kind"] == "release"), None)
    result["pre_click"] = (result["release"] or {}).get("pre_click")
    presses = [i for i, b in enumerate(buttons) if b["kind"] == "press"]
    if presses:
        i = presses[-1]
        release = next((b for b in buttons[i + 1 :] if b["kind"] == "release"), None)
        result["hang_up"] = {"press": buttons[i], "release": release}
    result["warnings"] = result["warnings"][:20]
    return result


class Follower:
    """A session's loop. It follows the serial log for the recorder's starts and stops; cuts each
    recording's datagrams out by its time window, from its Starting recorder to once the stream went
    quiet after its Stopping recorder, and saves it as a call when it lasted CALL_MIN_S; switches the
    click blanker between calls; and after a boot sets the endpoint, the dump and the blanker again.
    It keeps going through a bench or console that fails, trying again, until it has its calls or its
    time is up."""

    def __init__(
        self, console, receivers, out_dir, meta, session, calls, max_s, first_click, settle, clock=Clock, echo=True, hold_click=False
    ):
        self.console = console
        self.receivers = receivers  # {"stream": Receiver, "dump": Receiver}
        self.dir = Path(out_dir)
        self.meta = meta
        self.session = session
        self.calls_wanted = calls
        self.clock = clock
        self.t0 = session.t0
        self.deadline = self.t0 + max_s
        self.settle = settle
        self.echo = echo
        self.click_wanted = first_click
        # The blanker stays as the first call had it, for a session that measures one setting.
        self.hold_click = hold_click
        self.click_applied = None  # since the last boot, by this session
        self.targets_set = False
        self.device = "up"  # "booting" from a boot's banner, "settling" from its Startup complete
        self.boot_at = self.ready_at = self.retry_at = 0.0
        self.call = None
        self.window_floor = -math.inf
        self.buffers = {"stream": [], "dump": []}
        self.recent = deque(maxlen=5000)
        self.cursor = None
        self.poll_failing = None
        self.last_error = None
        self.grace_said = False
        for key in ("calls", "short_recordings", "boots", "click_changes", "warnings"):
            meta.setdefault(key, [])
        meta.setdefault("outside_calls", {"stream": 0, "dump": 0})
        self.log_file = open(self.dir / "session.log", "a")
        self.serial_file = open(self.dir / "serial.log", "a")

    def say(self, message):
        self.log_file.write(f"{utc_now()} {message}\n")
        self.log_file.flush()
        if self.echo:
            print(message, flush=True)

    def warn(self, message):
        self.meta["warnings"].append(message)
        self.say(f"warning: {message}")

    def rel(self, mono):
        return None if mono is None else round(mono - self.t0, 3)

    def line_mono(self, line):
        """A log line's bench time on the monotonic clock the datagrams' arrivals are on."""
        try:
            return line_unix(line) - (self.clock.time() - self.clock.monotonic())
        except (KeyError, TypeError, ValueError):
            return self.clock.monotonic()

    def write_meta(self):
        self.meta["console"] = self.session.events
        path = self.dir / "meta.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.meta, indent=2, default=analysis._json_default) + "\n")
        os.replace(tmp, path)

    # The loop.

    def follow(self):
        self.cursor = self.console.log_cursor()
        self.meta["log_cursor_start"] = self.cursor
        self.say(
            f"Following the serial log from cursor {self.cursor} for {self.calls_wanted} calls of {CALL_MIN_S} s or more, "
            f"until {datetime.datetime.fromtimestamp(self.clock.time() + self.deadline - self.clock.monotonic(), datetime.timezone.utc):%Y-%m-%d %H:%M} UTC"
        )
        try:
            state = self.session.state()
            self.meta["state_before"] = state
            if state.get("recording"):
                self.warn("the device is recording as the session starts: that recording is not a call")
        except Exception as error:  # noqa: BLE001 - the state is a record, not a need
            self.warn(f"state: {error}")
        self.reconcile()
        while True:
            self.drain()
            self.poll()
            self.close_if_quiet()
            reason = self.finished()
            if reason:
                return reason
            self.reconcile()
            self.clock.sleep(POLL_S)

    def finished(self):
        if len(self.meta["calls"]) >= self.calls_wanted:
            return f"{len(self.meta['calls'])} calls"
        now = self.clock.monotonic()
        if now < self.deadline:
            return None
        if self.call is None:
            return "--max-hours"
        if now >= self.deadline + GRACE_S:
            return "--max-hours, with a call in progress"
        if not self.grace_said:
            self.grace_said = True
            self.say(f"--max-hours is up: waiting up to {GRACE_S / 60:.0f} minutes for the call in progress")
        return None

    def finish(self, reason):
        """Saves the call in progress, tears down (dump off, endpoint remove, click on) and analyses."""
        self.meta["ended_by"] = reason
        try:
            self.drain()
            if self.call is not None:
                self.close_call(self.clock.monotonic(), f"the session ended ({reason})")
        except Exception:  # noqa: BLE001 - the teardown still has to run
            self.say("Saving the call in progress failed:\n" + traceback.format_exc())
        self.say(f"Ending ({reason}): tearing down")
        self.session.teardown(self.meta["warnings"])
        try:
            self.session.call("click on")
        except Exception as error:  # noqa: BLE001
            self.warn(f"teardown 'click on': {error}")
        self.meta["ended_utc"] = utc_now()
        self.write_meta()
        self.log_file.flush()
        self.serial_file.close()

    def drain(self):
        """Moves what the receivers got into the session's buffers; between calls, drops what is too
        old to belong to one."""
        for name, receiver in self.receivers.items():
            n = len(receiver.datagrams)
            if n:
                self.buffers[name].extend(receiver.datagrams[:n])
                del receiver.datagrams[:n]
        if self.call is None:
            keep = self.clock.monotonic() - KEEP_S
            for name, buffer in self.buffers.items():
                old = sum(1 for t, _ in buffer if t < keep)
                if old:
                    self.meta["outside_calls"][name] += old
                    self.buffers[name] = [d for d in buffer if d[0] >= keep]

    def last_arrival(self):
        last = [buffer[-1][0] for buffer in self.buffers.values() if buffer]
        return max(last) if last else None

    def poll(self):
        try:
            answer = self.console._call("GET", "/log", params={"since": self.cursor, "limit": 5000}, timeout=30)
        except Exception as error:  # noqa: BLE001 - the bench may restart or lose its page: keep trying
            if self.poll_failing is None:
                self.poll_failing = self.clock.monotonic()
                self.say(f"The bench log cannot be read: {error}; trying again every {POLL_S} s")
            return
        if self.poll_failing is not None:
            self.say(f"The bench log answers again, after {self.clock.monotonic() - self.poll_failing:.0f} s")
            self.poll_failing = None
        if answer.get("truncated"):
            self.warn(f"the bench log no longer holds every line after cursor {self.cursor}: read /work/.bench for them")
        for line in answer.get("lines") or []:
            if line["cursor"] <= self.cursor:
                continue
            self.cursor = line["cursor"]
            self.handle(line)

    def handle(self, line):
        self.serial_file.write(f"{line['time']} {line['cursor']} {'=' if line.get('marker') else '|'} {line['text']}\n")
        self.serial_file.flush()
        self.recent.append(line)
        if self.call is not None:
            self.call["lines"].append(line)
        text = line["text"]
        if line.get("marker"):
            if not text.startswith("console: "):
                self.say(f"Bench: {text}")
            return
        if BOOT_BANNER in text:
            self.on_boot(line)
        elif STARTUP_COMPLETE in text:
            self.on_startup(line)
        elif START_LINE.search(text):
            self.on_start(line)
        elif STOP_LINE.search(text):
            self.on_stop(line)
        elif self.call is not None and (RELEASED_LINE.search(text) or PRESSED_LINE.search(text)):
            self.say(f"  {text.removeprefix(PROMPT)}")

    # The device's events.

    def forget_setup(self):
        """A boot cleared the endpoint, the dump and the blanker's state."""
        self.targets_set = False
        self.click_applied = None
        self.session.active.clear()

    def on_boot(self, line):
        self.say(f"The device boots (cursor {line['cursor']}): the endpoint, the dump and the blanker go on again after it")
        if self.call is not None:
            self.close_call(self.clock.monotonic(), "a boot")
        self.forget_setup()
        self.device = "booting"
        self.boot_at = self.clock.monotonic()
        self.meta["boots"].append({"cursor": line["cursor"], "utc": line["time"], "at_s": self.rel(self.line_mono(line))})

    def on_startup(self, line):
        if self.device != "booting":
            # A boot whose banner the log missed.
            self.forget_setup()
        self.device = "settling"
        self.ready_at = self.clock.monotonic() + self.settle
        self.say(f"Startup complete: setting the device up in {self.settle:g} s")

    def on_start(self, line):
        mono = self.line_mono(line)
        if self.call is not None:
            c = self.call
            if c.get("stop_mono") is None:
                boundary, why = mono - WINDOW_MARGIN_S, "the next Starting recorder, without a Stopping recorder"
            else:
                boundary, why = max(c["stop_mono"] + (mono - c["stop_mono"]) / 2, mono - WINDOW_MARGIN_S), "stop"
            self.close_call(max(boundary, c["window_start"]), why)
        if self.device != "up":
            self.device = "up"
            if not self.targets_set:
                self.warn("a recording started before the session had set the device up again after a boot: setting it up now")
        self.call = {
            "start_mono": mono,
            "start_cursor": line["cursor"],
            "start_utc": line["time"],
            "click": self.click_applied,
            "click_wanted": self.click_wanted,
            "targets_set": self.targets_set,
            "window_start": max(self.window_floor, mono - WINDOW_MARGIN_S),
            "lines": [l for l in self.recent if self.line_mono(l) >= mono - CONTEXT_S],
        }
        self.say(f"Recording starts (cursor {line['cursor']}), click blanker {self.click_applied or 'unknown'}")

    def on_stop(self, line):
        c = self.call
        if c is None or c.get("stop_mono") is not None:
            self.say(f"Stopping recorder (cursor {line['cursor']}) without a start the session saw: ignored")
            return
        c.update(stop_mono=self.line_mono(line), stop_cursor=line["cursor"], stop_utc=line["time"])
        self.say(f"Recording stops after {c['stop_mono'] - c['start_mono']:.1f} s")

    def close_if_quiet(self):
        c = self.call
        if c is None or c.get("stop_mono") is None:
            return
        now = self.clock.monotonic()
        last = self.last_arrival()
        quiet = last is None or now - last >= QUIET_S
        since_stop = now - c["stop_mono"]
        if (quiet and since_stop >= QUIET_S) or since_stop >= CLOSE_CAP_S:
            self.close_call(now, "stop" if quiet else f"stop, the datagrams still coming {CLOSE_CAP_S:g} s after it")

    def close_call(self, end, why):
        c, self.call = self.call, None
        c["window_end"], c["ended_by"] = end, why
        self.window_floor = end
        parts = {}
        for name, buffer in self.buffers.items():
            before = sum(1 for t, _ in buffer if t < c["window_start"])
            self.meta["outside_calls"][name] += before
            parts[name] = [d for d in buffer if c["window_start"] <= d[0] < end]
            self.buffers[name] = [d for d in buffer if d[0] >= end]
        record = self.save_call(c, parts)
        if record is not None and len(self.meta["calls"]) < self.calls_wanted and not self.hold_click:
            had = record["click"] or self.click_wanted
            self.click_wanted = "on" if had == "off" else "off"

    def save_call(self, c, parts):
        stop = c.get("stop_mono")
        seconds = (stop if stop is not None else c["window_end"]) - c["start_mono"]
        record = {
            "start_utc": c["start_utc"],
            "stop_utc": c.get("stop_utc"),
            "seconds": round(seconds, 2),
            "start_s": self.rel(c["start_mono"]),
            "stop_s": self.rel(stop),
            "window_s": [self.rel(c["window_start"]), self.rel(c["window_end"])],
            "start_cursor": c["start_cursor"],
            "stop_cursor": c.get("stop_cursor"),
            "ended_by": c["ended_by"],
            "click": c["click"],
            "click_wanted": c["click_wanted"],
            "targets_set_at_start": c["targets_set"],
            "datagrams": {name: len(part) for name, part in parts.items()},
        }
        if seconds < CALL_MIN_S:
            self.meta["short_recordings"].append(record)
            self.write_meta()
            self.say(f"A {seconds:.1f} s recording, under {CALL_MIN_S} s: a mis-press, not a call; the blanker stays {c['click']}")
            return None
        k = len(self.meta["calls"]) + 1
        record = {"call": k, **record}
        stream, record["stream"] = stream_recording(parts["stream"])
        write_wav(self.dir / f"call-{k}-stream.wav", stream)
        record["dump"], _ = write_dump(self.dir, f"call-{k}", parts["dump"])
        write_serial(self.dir / f"call-{k}-serial.log", c["lines"])
        record["firmware"] = parse_call_lines(c["lines"], c["start_cursor"])
        self.meta["calls"].append(record)
        self.write_meta()
        release = record["firmware"]["release"]
        self.say(
            f"Call {k} saved: {seconds:.1f} s, click blanker {c['click']}, {len(stream) / RATE:.1f} s of stream "
            f"({record['stream'].get('missing', 0)} packets missing), "
            + (f"released at {release['ms']:.0f} ms" if release else "no release logged")
        )
        try:
            self.say(save_session(self.dir, analyze_session(self.dir)))
        except Exception:  # noqa: BLE001 - the analysis runs again at the end; the session goes on
            self.say("The analysis failed:\n" + traceback.format_exc())
        return record

    # Setting the device up.

    def reconcile(self):
        """Sets the endpoint and the dump when a boot cleared them, and the blanker to the state the
        next call is to have; between calls, as the device is up and settled."""
        now = self.clock.monotonic()
        if now < self.retry_at:
            return
        if self.device == "booting":
            if now - self.boot_at < BOOT_TIMEOUT_S:
                return
            self.say(f"No Startup complete within {BOOT_TIMEOUT_S} s of the boot: setting the device up anyway")
            self.device = "up"
        if self.device == "settling":
            if now < self.ready_at:
                return
            self.device = "up"
        try:
            if not self.targets_set:
                self.session.add_targets()
                self.targets_set = True
                self.say(f"Endpoint {self.session.mic_target} and dump {self.session.dump_target} set")
            if self.call is None and self.click_applied != self.click_wanted:
                self.set_click(self.click_wanted)
            self.last_error = None
        except Exception as error:  # noqa: BLE001 - the bench or the device may be away: try again
            text = str(error)
            if text != self.last_error:
                self.say(f"Setting the device up failed: {text}; trying again every {RETRY_S:.0f} s")
            self.last_error = text
            self.retry_at = now + RETRY_S

    def set_click(self, state):
        event = self.session.call(f"click {state}")
        reply = event.get("reply") or []
        if any(CONSOLE_REFUSED.search(text) for text in reply):
            raise ConsoleError(f"click {state}: {' / '.join(reply)}")
        self.click_applied = state
        readback = None
        try:
            readback = click_state(self.session.call("click").get("reply"))
        except ConsoleError as error:
            self.say(f"Reading the blanker back failed: {error}")
        self.meta["click_changes"].append({"at_s": self.rel(self.clock.monotonic()), "utc": utc_now(), "state": state, "reply": reply, "readback": readback})
        self.write_meta()
        if readback is not None and readback != state:
            self.warn(f"click {state} reads back as {readback}")
        self.say(f"Click blanker {state} for the next call (reads back {readback or 'unknown'})")


def session(args):
    from echo_test import public_host

    host = args.public_host or public_host()
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.out) / f"{stamp}-{args.label}"
    mic_target, dump_target = f"{host}:{MIC_PORT}", f"{host}:{DUMP_PORT}"

    console = CursorConsole()
    missing = {"endpoint", "dump", "click", "state"} - console.commands()
    if missing:
        sys.exit(f"The firmware's console lacks {', '.join(sorted(missing))}")
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "label": args.label,
        "kind": "onset-session",
        "started_utc": stamp,
        "t0_utc": utc_now(),
        "args": {k: v for k, v in vars(args).items() if k != "func"},
        "mic_target": mic_target,
        "dump_target": dump_target,
        "rate": RATE,
    }
    receivers = {
        "stream": capture.Receiver(capture.bind_udp(MIC_PORT), "mic"),
        "dump": capture.Receiver(capture.bind_udp(DUMP_PORT), "dump"),
    }
    for receiver in receivers.values():
        receiver.start()
    target = Session(console, time.monotonic(), mic_target, dump_target, args.settle)
    follower = Follower(
        console,
        receivers,
        out_dir,
        meta,
        target,
        args.calls,
        args.max_hours * 3600,
        args.first_click,
        args.settle,
        hold_click=args.hold_click,
    )
    print(f"Session directory {out_dir}", flush=True)
    signal.signal(signal.SIGTERM, _interrupt)
    for sig in (signal.SIGHUP, signal.SIGINT):
        # nohup ignores SIGHUP, and a shell's `&` SIGINT: a detached session keeps that.
        if signal.getsignal(sig) is not signal.SIG_IGN:
            signal.signal(sig, _interrupt)
    reason = "error"
    try:
        reason = follower.follow()
    except KeyboardInterrupt:
        reason = "a signal"
    except Exception:  # noqa: BLE001 - a bug still tears down and saves
        follower.say("The session failed:\n" + traceback.format_exc())
    try:
        follower.finish(reason)
    except KeyboardInterrupt:
        meta["warnings"].append("teardown interrupted")
        follower.write_meta()
    finally:
        for receiver in receivers.values():
            receiver.stop()
    meta["senders"] = {name: dict(receiver.senders) for name, receiver in receivers.items()}
    follower.write_meta()
    if meta["calls"]:
        follower.say(save_session(out_dir, analyze_session(out_dir)))
    follower.say(f"Done: {out_dir}")
    if reason == "error":
        sys.exit(1)


# --- The session's analysis ---------------------------------------------------------------------------

SESSION_POP_SPAN = 2 * RATE
RELEASE_WINDOW = (int(-0.010 * RATE), int(0.060 * RATE))
RELEASE_AROUND = int(0.300 * RATE)
POP_NEAR = int(0.060 * RATE)
SPEECH_FRAME = int(0.010 * RATE)
SPEECH_OVER_DB = 15.0
SPEECH_HEAD = int(0.100 * RATE)
FLOOR_SPAN = RATE // STEADY_FRAME  # the quietest second, in 32 ms frames
SESSION_SIGNALS = ("stream", "in")


def release_measures(x, frame):
    """The window from 10 ms before the release to 60 ms after it: its peak and 1-2 kHz share; and the
    peak of the ±300 ms around the release outside that window, to show whether the release stands out."""
    if frame is None:
        return None
    lo, hi = frame + RELEASE_WINDOW[0], frame + RELEASE_WINDOW[1]
    window = analysis.take(x, lo, hi)
    if not len(window):
        return None
    around = np.concatenate([analysis.take(x, frame - RELEASE_AROUND, lo), analysis.take(x, hi, frame + RELEASE_AROUND)])
    peak = to_dbfs(np.abs(window).max())
    around_peak = to_dbfs(np.abs(around).max()) if len(around) else None
    share = band_share(window, *RING_BAND, demean=True)
    return {
        "window_peak_dbfs": round(peak, 1),
        "window_1_2k_share": None if share is None else round(share, 3),
        "around_peak_dbfs": None if around_peak is None else round(around_peak, 1),
        "stands_out_db": None if around_peak is None else round(peak - around_peak, 1),
    }


def room_floor(x):
    """The median 32 ms RMS of the call's quietest second, in dBFS, and where that second starts; 32 ms
    frames of exact silence (lost packets) are left out."""
    n = len(x) // STEADY_FRAME
    if n < 2:
        return None, None
    power = np.mean(np.square(x[: n * STEADY_FRAME].reshape(n, STEADY_FRAME)), axis=1)
    span = min(FLOOR_SPAN, n)
    best = None
    for i in range(n - span + 1):
        frames = power[i : i + span]
        frames = frames[frames > 0]
        if len(frames) < 0.8 * span:
            continue
        energy = float(frames.mean())
        if best is None or energy < best[0]:
            best = (energy, i, frames)
    if best is None:
        return None, None
    level = 10 * np.log10(best[2] / FS**2)
    return round(float(np.median(level)), 1), round(best[1] * STEADY_FRAME / RATE, 2)


def call_signal(x, release_frame):
    """One call's signal: the thump numbers `analyze` has, the release's window, the first 2 s's pops,
    and where the speech starts."""
    if x is None or len(x) < STEP_SPAN:
        return None
    start = signal_metrics(x)
    pops = find_pops(x, SESSION_POP_SPAN)
    for pop in pops:
        pop["near_release"] = None if release_frame is None else abs(round(pop["time_s"] * RATE) - release_frame) <= POP_NEAR
    floor, floor_at = room_floor(x)
    rms10 = frame_rms_dbfs(x, SPEECH_FRAME)
    speech_ms = None
    if floor is not None:
        above = np.flatnonzero(rms10 > floor + SPEECH_OVER_DB)
        speech_ms = int(above[0]) * SPEECH_FRAME * 1000 // RATE if len(above) else None
    return {
        "seconds": round(len(x) / RATE, 2),
        "step_dbfs": start["step_dbfs"],
        "step_mean": start["step_mean"],
        "onset_ms": start["onset_ms"],
        "step2": start["step2"],
        "release": release_measures(x, release_frame),
        "pops": pops,
        "floor_dbfs": floor,
        "floor_at_s": floor_at,
        "speech_ms": speech_ms,
        "head_10ms_dbfs": [round(float(v), 1) for v in rms10[: SPEECH_HEAD // SPEECH_FRAME]],
    }


def analyze_session(session_dir):
    session_dir = Path(session_dir)
    meta = json.loads((session_dir / "meta.json").read_text())
    result = {
        "session": session_dir.name,
        "label": meta.get("label"),
        "ended_by": meta.get("ended_by"),
        "short_recordings": len(meta.get("short_recordings") or []),
        "boots": len(meta.get("boots") or []),
        "calls": [],
        "notes": list(meta.get("warnings") or []),
    }
    for call in meta.get("calls") or []:
        k = call["call"]
        lines = read_serial(session_dir / f"call-{k}-serial.log")
        firmware = parse_call_lines(lines, call["start_cursor"]) if lines is not None else call.get("firmware") or {}
        release = firmware.get("release") or {}
        frame = release.get("frame")
        stream = read_wav(session_dir / f"call-{k}-stream.wav")
        dump_in = read_wav(session_dir / f"call-{k}-dump-in.wav")
        mic = dump_in[:, 0] if dump_in is not None and dump_in.ndim == 2 else None
        if frame is None:
            result["notes"].append(f"call {k}: no button release logged before a press")
        if (call.get("stream") or {}).get("missing"):
            result["notes"].append(f"call {k}: {call['stream']['missing']} stream packets missing, as silence")
        result["calls"].append(
            {
                "call": k,
                "click": call.get("click"),
                "seconds": call.get("seconds"),
                "start_utc": call.get("start_utc"),
                "ended_by": call.get("ended_by"),
                "firmware": firmware,
                "stream_packets": call.get("stream"),
                "signals": {"stream": call_signal(stream, frame), "in": call_signal(mic, frame)},
            }
        )
    result["by_click"] = {}
    for state in ("off", "on"):
        calls = [c for c in result["calls"] if c["click"] == state]
        released = [c["signals"]["stream"] for c in calls if c["signals"]["stream"] and c["signals"]["stream"]["release"]]
        result["by_click"][state] = {
            "calls": len(calls),
            "with_release": len(released),
            "stream_pop_at_release": sum(1 for m in released if any(p["near_release"] for p in m["pops"])),
            "stream_stands_out_db_median": (
                round(float(np.median([m["release"]["stands_out_db"] for m in released if m["release"]["stands_out_db"] is not None])), 1)
                if any(m["release"]["stands_out_db"] is not None for m in released)
                else None
            ),
        }
    return result


def session_table(result):
    def pair(entry, render):
        return "/".join(render(entry["signals"].get(name)) for name in SESSION_SIGNALS)

    def per(key, spec):
        return lambda m: "-" if not m else fmt(m[key], spec)

    def rel(key, spec, scale=1):
        return lambda m: "-" if not m or not m["release"] or m["release"][key] is None else fmt(scale * m["release"][key], spec)

    def pops(m):
        if not m:
            return "-"
        if not m["pops"]:
            return "0"
        return ",".join(f"{p['time_s']:.2f}{'*' if p['near_release'] else ''}" for p in m["pops"])

    def release(entry, key, spec):
        r = (entry["firmware"] or {}).get("release")
        return "-" if not r else fmt(r[key], spec)

    def blank(entry):
        r = (entry["firmware"] or {}).get("release")
        return "-" if not r else ("yes" if r["blanked"] else "no")

    def pre_click(entry):
        p = (entry["firmware"] or {}).get("pre_click")
        return fmt(p["ms"], ".0f") if p and p["found"] else "-"

    columns = [
        ("call", lambda e: str(e["call"])),
        ("click", lambda e: e["click"] or "?"),
        ("s", lambda e: fmt(e["seconds"], ".0f")),
        ("rel ms", lambda e: release(e, "ms", ".0f")),
        ("held", lambda e: release(e, "held_ms", "d")),
        ("blank", blank),
        ("fw P", lambda e: release(e, "peak_dbfs", ".1f")),
        ("pre ms", pre_click),
        ("win dBFS", lambda e: pair(e, rel("window_peak_dbfs", ".1f"))),
        ("1-2k%", lambda e: pair(e, rel("window_1_2k_share", ".0f", 100))),
        ("around", lambda e: pair(e, rel("around_peak_dbfs", ".1f"))),
        ("pops s", lambda e: pair(e, pops)),
        ("step dBFS", lambda e: pair(e, per("step_dbfs", ".1f"))),
        ("onset ms", lambda e: pair(e, per("onset_ms", ".0f"))),
        ("floor", lambda e: pair(e, per("floor_dbfs", ".0f"))),
        ("speech ms", lambda e: pair(e, per("speech_ms", "d"))),
        ("drop", lambda e: fmt((e["firmware"] or {}).get("dropped_ms"), "d")),
    ]
    rows = [[name for name, _ in columns]] + [[render(e) for _, render in columns] for e in result["calls"]]
    widths = [max(len(row[i]) for row in rows) for i in range(len(columns))]
    out = [
        f"{result['session']}  (calls {len(result['calls'])}, mis-presses {result['short_recordings']}, boots {result['boots']}; "
        + (f"ended by {result['ended_by']})" if result["ended_by"] else "still running)"),
        "cells stream/in: the mic stream and the AFE's input mic; times from the recording's first frame; "
        "pops s: * within 60 ms of the release",
    ]
    for row in rows:
        out.append("  ".join(cell.rjust(width) for cell, width in zip(row, widths)))
    for e in result["calls"]:
        fw = e["firmware"] or {}
        r = fw.get("release")
        if not r:
            opened = "no release"
        elif r["blanked"]:
            opened = f"blanked frames {r['blanked'][0]}-{r['blanked'][1]}"
        else:
            opened = f"not blanked ({r['reason']})"
        heads = "/".join(
            " ".join(f"{v:.0f}" for v in m["head_10ms_dbfs"]) if m else "-" for m in (e["signals"][name] for name in SESSION_SIGNALS)
        )
        hang = fw.get("hang_up")
        if hang:
            press, back = hang["press"], hang["release"]
            hang_text = f"press {press['ms'] / 1000:.2f} s {fmt(press['peak_dbfs'], '.1f')} dBFS"
            if back:
                hang_text += f", release {back['ms'] / 1000:.2f} s {fmt(back['peak_dbfs'], '.1f')} dBFS"
        else:
            hang_text = "-"
        out.append(f"call {e['call']}: {opened}; first 100 ms, 10 ms RMS dBFS: {heads}; hang-up {hang_text}")
    for state, s in result["by_click"].items():
        if s["calls"]:
            out.append(
                f"click {state}: {s['calls']} calls, {s['with_release']} with a release; a stream pop at it in "
                f"{s['stream_pop_at_release']}; the release's window over its surroundings, median {fmt(s['stream_stands_out_db_median'], '.1f')} dB"
            )
    for note in result["notes"]:
        out.append(f"note: {note}")
    return "\n".join(out)


def save_session(session_dir, result):
    (Path(session_dir) / "session-analysis.json").write_text(json.dumps(result, indent=2, default=analysis._json_default) + "\n")
    return session_table(result)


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
    print()
    selftest_session(check)
    print("selftest passed" if ok else "selftest FAILED")
    return ok


# The session's selftest: the Follower against a fake bench on a virtual clock. Two calls of 4 s with
# speech from frame 0 and a release click at RELEASE_FRAME, which the first call (blanker off) keeps
# and the second (on) blanks, before the AFE and the dump's input as the firmware does; a 0.8 s
# mis-press between them, then a boot. The fake device sends the stream and the dump only while the
# session has its endpoint and dump set, and a boot clears both.
EPOCH = datetime.datetime(2026, 12, 4, 20, 0, tzinfo=datetime.timezone.utc).timestamp()
FAKE_HOST = "10.0.0.9"
SPEECH_DBFS, ROOM_DBFS = -35.0, -60.0
SPEECH_SPANS = ((0.0, 1.2), (3.0, 3.6))  # 1.2-3.0 s is the room alone: the quietest second
CALL_S, MISPRESS_S = 4.0, 0.8
RELEASE_FRAME, RELEASE_HELD_MS, RELEASE_PEAK = 9600, 1350, -1
BLANK_SPAN = (-80, 560)  # the blanker's frames around a release: 5 ms before to 35 ms after, the end exclusive
# The pre-click's line, logged only, after a blanked release's: its bucket 30 ms before the release, its
# peak and dB over the window, and what the blanker blanks around it, 2 ms before to 14 ms after.
PRE_CLICK_FRAME, PRE_CLICK_PEAK, PRE_CLICK_OVER = RELEASE_FRAME - 480, -12, 31
PRE_CLICK_SPAN = (-32, 224)
HANG_PRESS, HANG_RELEASE = 59200, 61120  # logged only
SESSION_PLAN = [(5.0, "call", "off"), (15.0, "mis-press", None), (20.0, "boot", None), (35.0, "call", "on")]


class FakeClock:
    def __init__(self, advance):
        self.now = 0.0
        self.advance = advance

    def monotonic(self):
        return self.now

    def time(self):
        return EPOCH + self.now

    def sleep(self, seconds):
        self.now += seconds
        self.advance(self.now)


class FakeReceiver:
    def __init__(self):
        self.datagrams = []
        self.senders = Counter()


class FakeBench(CursorConsole):
    """The bench's API and the device behind it: the planned log lines and datagrams come out as the
    virtual clock passes them; console lines are answered at once, with their marker and prompt."""

    def __init__(self, events):
        super().__init__(url="http://fake-bench")
        self.clock = FakeClock(self.advance)
        self.events = sorted(events, key=lambda e: e[0])
        self.lines = []
        self.cursor = 1000
        self.device = {"up": True, "endpoint": False, "dump": False, "click": "on"}
        self.sent = []
        self.receivers = {"stream": FakeReceiver(), "dump": FakeReceiver()}

    def log(self, text, at=None, marker=False):
        self.cursor += 1
        stamp = datetime.datetime.fromtimestamp(EPOCH + (self.clock.now if at is None else at), datetime.timezone.utc)
        line = {"cursor": self.cursor, "time": stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z"), "text": text}
        if marker:
            line["marker"] = True
        self.lines.append(line)
        return line

    def advance(self, now):
        while self.events and self.events[0][0] <= now:
            at, kind, payload = self.events.pop(0)
            if kind == "line":
                self.log(payload, at)
                if BOOT_BANNER in payload:
                    self.device.update(up=False, endpoint=False, dump=False, click="on")
                elif STARTUP_COMPLETE in payload:
                    self.device["up"] = True
            elif self.device["endpoint" if kind == "stream" else "dump"]:
                self.receivers[kind].datagrams.append((at, payload))

    def reply(self, line):
        words, device = line.split(), self.device
        if not device["up"]:
            return ["The device has not started yet; it starts once the network is up"]
        if words == ["state"]:
            return [json.dumps({"recording": False, "audio_config": {}})]
        if words[:2] == ["endpoint", "add"]:
            device["endpoint"] = True
            return [words[2]]
        if words[:2] == ["endpoint", "remove"]:
            device["endpoint"] = False
            return ["No endpoints"]
        if words == ["dump", "off"]:
            device["dump"] = False
            return ["Not dumping"]
        if words[0] == "dump":
            device["dump"] = True
            return [f"Dumping to {words[1]}", "Not recording: the AFE runs, and the dump sends, once recording is on"]
        if words[0] == "click":
            if len(words) > 1:
                device["click"] = words[1]
            return [f"The click blanker is {device['click']}"]
        return ["Unknown command; help lists them"]

    def _call(self, method, path, body=None, params=None, timeout=60):
        if path == "/status":
            return {"log": {"cursor": self.cursor}}
        if path == "/console":
            self.sent.append(body["line"])
            marker = self.log(f"console: {body['line']}", marker=True)
            self.last_cursor = marker["cursor"]
            for text in self.reply(body["line"]):
                self.log(text)
            self.log(PROMPT)
            return {"cursor": marker["cursor"]}
        if path == "/log":
            since = int(params.get("since") or 0)
            after = [l for l in self.lines if l["cursor"] > since]
            if "wait" in params:
                for i, l in enumerate(after):
                    if not l.get("marker") and re.search(params["wait"], l["text"]):
                        return {"lines": after[: i + 1], "match": l, "cursor": l["cursor"]}
                raise ConsoleError("GET /log: 504 timed_out")
            batch = after[: int(params.get("limit", 500))]
            return {"lines": batch, "cursor": batch[-1]["cursor"] if batch else since, "truncated": False}
        raise ConsoleError(f"{method} {path}: 404 not_found")


def _speech(rng, n):
    """Speech's stand-in: 150-700 Hz noise at SPEECH_DBFS RMS, steady from its first sample."""
    import scipy.signal as sps

    sos = sps.butter(4, (150, 700), btype="bandpass", fs=RATE, output="sos")
    x = sps.sosfilt(sos, rng.standard_normal(n + RATE))[RATE:]
    return x * FS * 10 ** (SPEECH_DBFS / 20) / math.sqrt(float(np.mean(np.square(x))))


def _session_audio(rng, seconds, blanked, click):
    """A recording's mic (dump-in) and stream, alike: the room, the speech, and with `click` the
    release's click, unless blanked."""
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    gate = np.zeros(n)
    for lo, hi in SPEECH_SPANS:
        gate[int(lo * RATE) : int(hi * RATE)] = 1
    mic = rng.standard_normal(n) * FS * 10 ** (ROOM_DBFS / 20) + gate * _speech(rng, n)
    if click:
        mic += _pop(t, RELEASE_FRAME / RATE)
    mic = np.clip(np.round(mic), -32768, 32767).astype(np.int16)
    if blanked:
        mic[RELEASE_FRAME + BLANK_SPAN[0] : RELEASE_FRAME + BLANK_SPAN[1]] = 0
    return mic, mic.copy()


def _recording_events(at, mic, stream, dump):
    """A recording's datagrams, as the device sends them: the stream from counter 0, 512 frames each;
    the dump's input in two datagrams per chunk and its output in one, on `dump`'s running counters."""
    events = []
    reference = np.zeros(len(mic), np.int16)
    for j in range(len(stream) // CHUNK):
        arrival = at + 0.1 + (j + 1) * CHUNK / RATE
        lo, hi = j * CHUNK, (j + 1) * CHUNK
        events.append((arrival, "stream", j.to_bytes(4, "big") + stream[lo:hi].astype("<i2").tobytes()))
        inp = np.stack([mic[lo:hi], reference[lo:hi]], axis=1)
        for a in (0, 364):
            b = min(CHUNK, a + 364)
            header = capture.DUMP_HEADER.pack(capture.DUMP_MAGIC, dump["sequence"], dump["frame"] + lo + a, 0, 2, 0)
            dump["sequence"] += 1
            events.append((arrival + 0.001, "dump", header + inp[a:b].astype("<i2").tobytes()))
        header = capture.DUMP_HEADER.pack(capture.DUMP_MAGIC, dump["sequence"], dump["frame"] + lo, 1, 1, 0)
        dump["sequence"] += 1
        events.append((arrival + 0.002, "dump", header + stream[lo:hi].astype("<i2").tobytes()))
    dump["frame"] += len(stream) // CHUNK * CHUNK
    return events


def _call_lines(at, seconds, blanked):
    def line(offset, text):
        return (at + offset, f"I ({int((at + offset) * 1000)}) I2SRecordingDevice: {text}")

    def released(frame, held, how):
        return f"Button released at frame {frame} of the recording, held {held} ms: {how}"

    opening = f"blanked frames {RELEASE_FRAME + BLANK_SPAN[0]}-{RELEASE_FRAME + BLANK_SPAN[1]}" if blanked else "not blanked (blanking off)"
    pre_click = (
        f"Button release's pre-click at frame {PRE_CLICK_FRAME} of the recording: blanked frames "
        f"{PRE_CLICK_FRAME + PRE_CLICK_SPAN[0]}-{PRE_CLICK_FRAME + PRE_CLICK_SPAN[1]}, peak {PRE_CLICK_PEAK} dBFS, "
        f"{PRE_CLICK_OVER} dB over the window"
    )

    lines = [
        line(0, "Starting recorder"),
        line(0.01, "Recording starts at mic frame 80000; the block ended 350 us before its read returned"),
        line(0.1, "Dropped the first 38 ms of the AFE's output, made from before this recording"),
    ]
    if seconds >= CALL_MIN_S:
        lines += [
            line(RELEASE_FRAME / RATE + 0.04, f"{released(RELEASE_FRAME, RELEASE_HELD_MS, opening)}, peak {RELEASE_PEAK} dBFS"),
            *([line(RELEASE_FRAME / RATE + 0.041, pre_click)] if blanked else []),
            (at + 2.0, f"E ({int((at + 2) * 1000)}) I2SRecordingDevice: Starting recorder while device is still recording"),
            line(HANG_PRESS / RATE + 0.04, f"Button pressed at frame {HANG_PRESS} of the recording: not blanked, peak -18 dBFS"),
            line(HANG_RELEASE / RATE + 0.04, f"{released(HANG_RELEASE, 120, 'not blanked (short press)')}, peak -17 dBFS"),
        ]
    # The prompt shares the line, as a console reply leaves it.
    lines += [(at + seconds, f"{PROMPT}I ({int((at + seconds) * 1000)}) I2SRecordingDevice: Stopping recorder")]
    return [(t, "line", text) for t, text in lines]


def make_session_events(seed=5):
    """The plan's events, and per call its planted mic and stream."""
    rng = np.random.default_rng(seed)
    events, planted = [], []
    dump = {"sequence": 0, "frame": 0}
    for at, kind, click in SESSION_PLAN:
        if kind == "boot":
            events += [
                (at, "line", "ESP-ROM:esp32s3-20210327"),
                (at + 0.01, "line", "rst:0xc (RTC_SW_CPU_RST),boot:0x8 (SPI_FAST_FLASH_BOOT)"),
                (at + 4.0, "line", "I (3900) ApplicationBase: Startup complete"),
            ]
            dump = {"sequence": 0, "frame": 0}  # a boot starts the dump again
            continue
        seconds = CALL_S if kind == "call" else MISPRESS_S
        mic, stream = _session_audio(rng, seconds, blanked=click == "on", click=kind == "call")
        events += _call_lines(at, seconds, blanked=click == "on")
        events += _recording_events(at, mic, stream, dump)
        if kind == "call":
            planted.append({"click": click, "mic": mic, "stream": stream})
    return events, planted


def selftest_session(check):
    events, planted = make_session_events()
    bench = FakeBench(events)
    mic_target, dump_target = f"{FAKE_HOST}:{MIC_PORT}", f"{FAKE_HOST}:{DUMP_PORT}"
    with tempfile.TemporaryDirectory() as tmp:
        session_dir = Path(tmp) / "session"
        session_dir.mkdir()
        target = Session(bench, bench.clock.monotonic(), mic_target, dump_target, 2.0, clock=bench.clock)
        meta = {"label": "synthetic", "kind": "onset-session", "rate": RATE}
        follower = Follower(bench, bench.receivers, session_dir, meta, target, 2, 3600, "off", 2.0, clock=bench.clock, echo=False)
        reason = follower.follow()
        follower.finish(reason)
        follower.log_file.close()
        result = analyze_session(session_dir)
        session_text = save_session(session_dir, result)
        print(session_text)
        print()
        saved = json.loads((session_dir / "meta.json").read_text())
        stream_wavs = [read_wav(session_dir / f"call-{k}-stream.wav") for k in (1, 2)]
        mic_wavs = [read_wav(session_dir / f"call-{k}-dump-in.wav") for k in (1, 2)]
        serial_text = (session_dir / "serial.log").read_text()
        log_text = (session_dir / "session.log").read_text()

    check(reason == "2 calls", f"the session ends at its 2 calls ({reason!r})")
    check([c["click"] for c in saved["calls"]] == ["off", "on"], f"the blanker off, then on ({[c['click'] for c in saved['calls']]})")
    short = saved["short_recordings"]
    check(len(short) == 1 and abs(short[0]["seconds"] - MISPRESS_S) < 0.01, f"the mis-press kept apart, not a call ({[s['seconds'] for s in short]})")
    check(len(saved["boots"]) == 1, f"one boot ({len(saved['boots'])})")
    host_lines = [f"endpoint add {mic_target}", f"dump {dump_target}"]
    expected = (
        ["state", *host_lines, "click off", "click", "click on", "click", *host_lines, "click on", "click"]
        + ["dump off", f"endpoint remove {mic_target}", "click on"]
    )
    check(bench.sent == expected, f"the console: set up, flipped after call 1 only, set up again after the boot, torn down ({bench.sent})")
    for k, (want, stream, mic) in enumerate(zip(planted, stream_wavs, mic_wavs), 1):
        check(stream is not None and np.array_equal(stream, want["stream"]), f"call {k}: the stream as sent, whole")
        check(mic is not None and np.array_equal(mic[:, 0], want["mic"]), f"call {k}: the dump's mic as sent, whole")
    check("Button released at frame 9600" in serial_text and "Startup complete" in serial_text, "serial.log has the session's lines")
    check("mis-press" in log_text and "boots" in log_text, "session.log tells the mis-press and the boot")

    calls = result["calls"]
    check(len(calls) == 2, f"2 calls analysed ({len(calls)})")
    for e in calls:
        k, fw = e["call"], e["firmware"]
        blanked = e["click"] == "on"
        r = fw["release"] or {}
        check(
            r.get("frame") == RELEASE_FRAME and r.get("held_ms") == RELEASE_HELD_MS and r.get("peak_dbfs") == RELEASE_PEAK,
            f"call {k}: the release at frame {r.get('frame')}, held {r.get('held_ms')} ms, peak {r.get('peak_dbfs')} dBFS",
        )
        want_blank = [RELEASE_FRAME + BLANK_SPAN[0], RELEASE_FRAME + BLANK_SPAN[1]] if blanked else None
        check(
            r.get("blanked") == want_blank and (blanked or r.get("reason") == "blanking off"),
            f"call {k}: {'blanked ' + str(r.get('blanked')) if blanked else 'not blanked (' + str(r.get('reason')) + ')'}",
        )
        hang = fw["hang_up"] or {}
        press, back = hang.get("press") or {}, hang.get("release") or {}
        check(
            press.get("frame") == HANG_PRESS and back.get("frame") == HANG_RELEASE and back.get("reason") == "short press",
            f"call {k}: the hang-up's press and release, not blanked (short press)",
        )
        check(fw["dropped_ms"] == 38 and fw["recording_starts"] == {"mic_frame": 80000, "lateness_us": 350}, f"call {k}: the recording's start lines")
        want_pre_click = (
            {
                "found": True,
                "frame": PRE_CLICK_FRAME,
                "ms": PRE_CLICK_FRAME * 1000 / RATE,
                "blanked": [PRE_CLICK_FRAME + PRE_CLICK_SPAN[0], PRE_CLICK_FRAME + PRE_CLICK_SPAN[1]],
                "peak_dbfs": PRE_CLICK_PEAK,
                "over_db": PRE_CLICK_OVER,
            }
            if blanked
            else None
        )
        check(fw["pre_click"] == want_pre_click, f"call {k}: the pre-click {fw['pre_click']}")
        s, i = e["signals"]["stream"], e["signals"]["in"]
        click_dbfs = to_dbfs(POP_PEAK)
        if blanked:
            check(
                s["release"]["stands_out_db"] < 6 and s["release"]["window_peak_dbfs"] < -15,
                f"call {k}: the stream's release window {s['release']['window_peak_dbfs']} dBFS, "
                f"{s['release']['stands_out_db']} dB over its surroundings: blanked",
            )
            check(not any(p["near_release"] for p in s["pops"]), f"call {k}: no stream pop at the release ({s['pops']})")
        else:
            check(
                abs(s["release"]["window_peak_dbfs"] - click_dbfs) < 1 and s["release"]["stands_out_db"] > 15,
                f"call {k}: the stream's release window {s['release']['window_peak_dbfs']} dBFS (click {click_dbfs:.1f}), "
                f"{s['release']['stands_out_db']} dB over its surroundings",
            )
            near = [p for p in s["pops"] if p["near_release"]]
            check(len(near) == 1 and near[0]["ring_1_2k_share"] > 0.9, f"call {k}: one stream pop at the release, ringing at 1-2 kHz ({s['pops']})")
            check(
                s["release"]["window_1_2k_share"] > 0.1 > calls[1]["signals"]["stream"]["release"]["window_1_2k_share"],
                f"call {k}: the window's 1-2 kHz share {s['release']['window_1_2k_share']}, "
                f"blanked {calls[1]['signals']['stream']['release']['window_1_2k_share']}",
            )
        if blanked:
            check(
                i["release"]["window_peak_dbfs"] < -15 and not any(p["near_release"] for p in i["pops"]),
                f"call {k}: dump-in, after the blanker, blanked too: {i['release']['window_peak_dbfs']} dBFS",
            )
        else:
            check(
                abs(i["release"]["window_peak_dbfs"] - click_dbfs) < 1 and any(p["near_release"] for p in i["pops"]),
                f"call {k}: the click's level before the AFE, in dump-in: {i['release']['window_peak_dbfs']} dBFS",
            )
        for name, m in (("stream", s), ("in", i)):
            check(abs(m["floor_dbfs"] - ROOM_DBFS) < 1, f"call {k} {name}: the room floor {m['floor_dbfs']} dBFS (planted {ROOM_DBFS})")
            check(m["speech_ms"] == 0, f"call {k} {name}: speech from {m['speech_ms']} ms (planted 0)")
            head = m["head_10ms_dbfs"]
            check(
                len(head) == 10 and all(abs(v - SPEECH_DBFS) < 6 for v in head),
                f"call {k} {name}: the first 100 ms whole, 10 ms RMS {head} (planted {SPEECH_DBFS})",
            )
    by = result["by_click"]
    check(
        by["off"]["stream_pop_at_release"] == 1 and by["on"]["stream_pop_at_release"] == 0,
        f"by click: a stream pop at the release with the blanker off only ({by})",
    )
    # The table's cells are right-aligned under their headers, two spaces apart.
    table_lines = session_text.splitlines()
    header = next((l for l in table_lines if l.startswith("call  click")), "")
    at = header.find("pre ms")
    cells = [l[at : at + len("pre ms")].strip() for l in table_lines if l[:4].strip() in ("1", "2")] if at >= 0 else None
    check(
        cells == ["-", f"{PRE_CLICK_FRAME * 1000 / RATE:.0f}"],
        f"the table's pre ms: - with the blanker off, the pre-click's ms with it on ({cells})",
    )
    none_found = parse_call_lines(
        [
            {"cursor": 1, "text": "I (2000) I2SRecordingDevice: Starting recorder"},
            {
                "cursor": 2,
                "text": "I (2640) I2SRecordingDevice: Button released at frame 9600 of the recording, held 900 ms: "
                "blanked frames 9520-10160, peak -3 dBFS",
            },
            {"cursor": 3, "text": "I (2641) I2SRecordingDevice: Button release's pre-click: none found, the window's peak -41 dBFS, 12 dB over its median"},
        ],
        1,
    )
    check(
        none_found["pre_click"] == {"found": False, "peak_dbfs": -41, "over_db": 12} and none_found["release"]["frame"] == 9600,
        f"a pre-click line of none found parses, with its release ({none_found['pre_click']})",
    )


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

    p = sub.add_parser("session", help="follow real calls, detached: per call the stream, the dump and the log; the blanker alternating")
    p.add_argument("--label", required=True, help="the session's name, in its directory")
    p.add_argument("--calls", type=int, default=6, help=f"stop after this many calls of {CALL_MIN_S} s or more (6)")
    p.add_argument("--max-hours", type=float, default=8.0, help="stop after this long, a call in progress given 10 minutes (8)")
    p.add_argument("--first-click", choices=("on", "off"), default="off", help="the click blanker for the first call (off)")
    p.add_argument("--hold-click", action="store_true", help="keep the first call's blanker for every call, not alternating")
    p.add_argument("--settle", type=float, default=5.0, help="seconds after a boot's Startup complete before setting it up (5)")
    p.add_argument("--public-host", help="the address the intercom sends to (<env-id>.home, resolved)")
    p.add_argument("--out", default=str(RUNS_ROOT), help=f"where session directories go ({RUNS_ROOT})")

    p = sub.add_parser("analyze-session", help="analyse a session directory again")
    p.add_argument("dir")

    sub.add_parser("selftest", help="check the split and the analysis against a synthetic run and session")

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
    elif args.command == "session":
        if args.calls < 1 or args.max_hours <= 0:
            parser.error("--calls and --max-hours must be positive")
        session(args)
    elif args.command == "analyze-session":
        print(save_session(args.dir, analyze_session(args.dir)))
    elif args.command == "selftest":
        sys.exit(0 if selftest() else 1)


if __name__ == "__main__":
    main()
