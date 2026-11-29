"""A real call, recorded beside IntercomServer: the mic stream and the AFE dump while someone talks.

`listen` adds this pod as an extra mic endpoint and turns the AFE dump on, and leaves recording, the
volume and the far end to the call itself: IntercomServer starts and stops recording, ChatGPT or the
other intercom is the far end, and the person at the bench intercom is the near end. It plays nothing.
It records until it is stopped (Ctrl-C, SIGTERM) or its --duration runs out, then turns the dump off,
removes its endpoint and analyses what it got.

With no known far-end signal, the analysis classifies each 20 ms frame by the dump's reference (what
the speaker played) and microphone:

- far end only: the reference was active within the echo tail, and the mic is no louder than the
  echo the reference predicts;
- double talk: the reference was active, and what the mic has beyond the predicted echo stands
  DT_MARGIN_DB above what it usually has there, and NEAR_MARGIN_DB above the mic's floor;
- near end only: no reference, and the mic stands NEAR_MARGIN_DB above its own floor.

The echo prediction is offline and linear: the echo path's impulse response, from the whole
recording's cross-spectra (a near-end talker does not correlate with the reference, so the talk only
adds noise to it), convolved with the reference. What the mic has beyond it is the near end, or in
far-end-only frames the part of the echo no linear filter predicts (the 250 Hz rattle, W11). The
first SKIP_S of each recording is left out: the mic and the AFE are starting.
"""

import datetime
import json
import math
import re
import threading
import time
from pathlib import Path

import numpy as np
import scipy.signal as sps

import analysis
from analysis import RATE, read_wav, write_wav, xcorr

FRAME = RATE // 50  # 20 ms, the mic stream's packet
# The echo outlasts the sound that made it: a frame counts as far-end active when the reference was
# active in it or in the frames just before (FD's filter 4 is ~128 ms).
TAIL_FRAMES = 7
REF_ACTIVE_DBFS = -60.0
NEAR_MARGIN_DB = 12.0
DT_MARGIN_DB = 10.0
# What the mic usually has beyond the predicted echo: this percentile over the reference's frames.
BASELINE_PERCENTILE = 50
# The echo path's lags kept, in seconds.
IR_SPAN_S = (-0.005, 0.25)
SKIP_S = 0.5
# After a toggle, left out of both states: the change reaches the speaker through the player's lead.
TOGGLE_SETTLE_S = 0.5
# Double talk shorter than this is the echo's nonlinear part, not a talker (60 ms).
DT_MIN_FRAMES = 3
# The server's mic gate (IntercomServer, ChatGptConfiguration): a packet's RMS must stay at or above
# the threshold for 60 ms. 1500 today, 500 as slice 006 plans.
GATES = (1500, 500)
GATE_FRAMES = 3
# Near-end frames this close together are one utterance.
UTTERANCE_GAP_FRAMES = 10


def frame_power(x):
    n = len(x) // FRAME
    return np.mean(np.square(x[: n * FRAME].reshape(n, FRAME)), axis=1)


def to_db(p):
    return 10 * np.log10(np.maximum(p, 1e-13) / analysis.FULL_SCALE**2)


def runs(mask):
    """(start, end) of each run of True in a boolean array."""
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask.astype(np.int8), [0]))))
    return list(zip(edges[::2], edges[1::2]))


def ref_band_ratio(ref, sel):
    """The reference's 212-243 Hz band over its 400-1000 Hz band, in dB, over the selected frames:
    where a notch at 223 Hz shows."""
    frames = [ref[s * FRAME : e * FRAME] for s, e in runs(sel)]
    frames = [f for f in frames if len(f) >= 1024]
    if not frames:
        return None
    total = None
    for x in frames:
        f, p = sps.welch(x, RATE, nperseg=1024)
        p = p * len(x)
        total = p if total is None else total + p
    band = total[(f >= 212) & (f <= 243)].sum()
    mid = total[(f >= 400) & (f <= 1000)].sum()
    return round(float(10 * np.log10(band / mid)), 1)


def stat(values, fmt=None):
    values = np.asarray(values, float)
    values = values[np.isfinite(values)]
    if not len(values):
        return None
    return {
        "median": round(float(np.median(values)), 1),
        "p10": round(float(np.percentile(values, 10)), 1),
        "p90": round(float(np.percentile(values, 90)), 1),
    }


def gate(out_rms, near, utterances):
    """Per threshold: the share of near-end frames at or above it, and per utterance how long the
    gate takes to open (GATE_FRAMES in a row at or above it), or that it never does."""
    result = {}
    for threshold in GATES:
        above = out_rms >= threshold
        delays = []
        never = 0
        for start, end in utterances:
            opened = None
            for i in range(start, end - GATE_FRAMES + 1):
                if above[i : i + GATE_FRAMES].all():
                    opened = i + GATE_FRAMES
                    break
            if opened is None:
                never += 1
            else:
                delays.append((opened - start) * 20)
        result[str(threshold)] = {
            "near_frames_above": round(float(above[near].mean()), 2) if near.any() else None,
            "utterances": len(utterances),
            "never_opens": never,
            "open_after_ms": stat(delays),
        }
    return result


def echo_opens_gate(out_rms, far_only):
    """Per threshold: how often the residual echo alone holds the gate open, in seconds."""
    result = {}
    for threshold in GATES:
        hold = np.zeros(len(out_rms), bool)
        above = (out_rms >= threshold) & far_only
        for start, end in runs(above):
            if end - start >= GATE_FRAMES:
                hold[start:end] = True
        result[str(threshold)] = round(float(hold.sum()) * 0.02, 2)
    return result


def analyze_call(run_dir):
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text())
    dump_in = read_wav(run_dir / "dump-in.wav")
    dump_out = read_wav(run_dir / "dump-out.wav")
    result = {"run": run_dir.name, "label": meta.get("label"), "afe": meta.get("afe"), "notes": []}
    notes = result["notes"]
    if dump_in is None or dump_out is None or dump_in.ndim != 2 or len(dump_in) < RATE:
        notes.append("no dump, or under a second of it: nothing to analyse")
        return result
    mic, ref = dump_in[:, 0], dump_in[:, 1]
    result["seconds"] = round(len(mic) / RATE, 1)
    result["mic_clipped_samples"] = int(np.sum(np.abs(mic) >= analysis.NEAR_CLIP))

    # The echo delay, reference to mic; and the output against the mic.
    lo, hi = (int(s * RATE) for s in analysis.DELAY_RANGE_S)
    delay, delay_ratio, _ = xcorr(mic, ref, lo, hi)
    lag, lag_ratio, lag_corr = xcorr(dump_out, mic, -RATE // 2, RATE // 2)
    result["alignment"] = {
        "ref_to_mic_ms": round(delay * 1000 / RATE, 1),
        "ref_to_mic_peak_ratio": round(delay_ratio, 1),
        "mic_to_out_ms": round(lag * 1000 / RATE, 1),
        "mic_to_out_correlation": round(lag_corr, 2),
    }
    if lag_ratio < analysis.MIN_OUT_PEAK_RATIO and lag_corr < analysis.MIN_OUT_CORRELATION:
        notes.append("the AFE output correlates weakly with the mic: its frames may be off")

    ref_al = np.zeros_like(ref)
    if delay >= 0:
        ref_al[delay:] = ref[: len(ref) - delay]
    else:
        ref_al[:delay] = ref[-delay:]
    out_al = np.zeros_like(mic)
    if lag >= 0:
        take = dump_out[lag : lag + len(mic)]
        out_al[: len(take)] = take
    else:
        out_al[-lag : -lag + len(dump_out)] = dump_out[: len(mic) + lag]

    mic_p, ref_p, out_p = frame_power(mic), frame_power(ref_al), frame_power(out_al)
    n = min(len(mic_p), len(ref_p), len(out_p))
    mic_p, ref_p, out_p = mic_p[:n], ref_p[:n], out_p[:n]
    mic_db, ref_db, out_db = to_db(mic_p), to_db(ref_p), to_db(out_p)
    out_rms = np.sqrt(out_p)

    ref_active = ref_db > REF_ACTIVE_DBFS
    far_active = ref_active.copy()
    for k in range(1, TAIL_FRAMES):
        far_active[k:] |= ref_active[:-k]

    # The predicted echo, and what the mic has beyond it.
    ir = analysis.impulse_response(ref, mic)
    if ir is None or ref_active.sum() < 50:
        notes.append("under a second of far-end audio: no echo prediction, no double talk")
        echo = np.zeros_like(mic)
    else:
        h, zero = ir
        lo, hi = zero + int(IR_SPAN_S[0] * RATE), zero + int(IR_SPAN_S[1] * RATE)
        echo = sps.fftconvolve(ref, h[lo:hi])[zero - lo : zero - lo + len(ref)]
    echo_p = frame_power(echo)[:n]
    beyond_p = frame_power(mic - echo)[:n]
    beyond_db = 10 * np.log10(np.maximum(beyond_p, 1e-13) / np.maximum(echo_p, 1e-13))
    baseline_db = float(np.percentile(beyond_db[ref_active], BASELINE_PERCENTILE)) if ref_active.any() else math.nan

    valid = np.ones(n, bool)
    for start in [0] + list(meta.get("dump_session_starts", [])):
        valid[start // FRAME : (start + int(SKIP_S * RATE)) // FRAME] = False
    quiet_mic = mic_db[valid & ~far_active]
    mic_floor_db = float(np.percentile(quiet_mic, 10)) if len(quiet_mic) >= 50 else math.nan
    near_p = beyond_p
    near_db = to_db(near_p)
    near_only = valid & ~far_active & (mic_db > mic_floor_db + NEAR_MARGIN_DB)
    double_talk = (
        valid & far_active & (beyond_db > baseline_db + DT_MARGIN_DB) & (near_db > mic_floor_db + NEAR_MARGIN_DB)
    )
    for start, end in runs(double_talk):
        if end - start < DT_MIN_FRAMES:
            double_talk[start:end] = False
    far_only = valid & far_active & ~double_talk

    result["echo_prediction"] = {
        "beyond_echo_db": stat(beyond_db[valid & ref_active]),
        "erle_linear_db": round(-baseline_db, 1) if math.isfinite(baseline_db) else None,
    }
    result["mic_floor_dbfs"] = round(mic_floor_db, 1) if math.isfinite(mic_floor_db) else None
    result["seconds_by_kind"] = {
        "near_only": round(float(near_only.sum()) * 0.02, 1),
        "double_talk": round(float(double_talk.sum()) * 0.02, 1),
        "far_only": round(float(far_only.sum()) * 0.02, 1),
        "quiet": round(float((valid & ~far_active & ~near_only).sum()) * 0.02, 1),
    }

    gain_single = float(np.median((out_db - mic_db)[near_only])) if near_only.sum() >= 10 else math.nan
    result["near_only"] = {
        "mic_dbfs": stat(mic_db[near_only]),
        "out_dbfs": stat(out_db[near_only]),
        "out_rms": stat(out_rms[near_only]),
        "afe_gain_db": round(gain_single, 1) if math.isfinite(gain_single) else None,
    }
    if double_talk.sum() >= 10:
        dt_gain = out_db - near_db
        dt = {
            "near_est_dbfs": stat(near_db[double_talk]),
            "echo_est_dbfs": stat(to_db(echo_p)[double_talk]),
            "out_dbfs": stat(out_db[double_talk]),
            "afe_gain_on_near_db": stat(dt_gain[double_talk]),
        }
        if math.isfinite(gain_single):
            loss = gain_single - dt_gain[double_talk]
            dt["loss_vs_near_only_db"] = round(float(np.median(loss)), 1)
            dt["frames_10db_down"] = round(float((loss >= 10).mean()), 2)
        result["double_talk"] = dt
    else:
        result["double_talk"] = None
        notes.append("under 0.2 s of double talk found")
    loud = np.convolve(out_p, np.ones(5) / 5, mode="same")
    result["far_only"] = {
        "out_dbfs": stat(out_db[far_only]),
        "out_loudest_100ms_dbfs": round(float(to_db(loud[far_only].max())), 1) if far_only.any() else None,
        "erle_db": stat((mic_db - out_db)[far_only & ref_active]),
        "echo_holds_gate_open_s": echo_opens_gate(out_rms, far_only),
    }

    utterances = []
    near_any = near_only | double_talk
    for start, end in runs(near_any):
        if utterances and start - utterances[-1][1] <= UTTERANCE_GAP_FRAMES:
            utterances[-1] = (utterances[-1][0], end)
        else:
            utterances.append((start, end))
    utterances = [(s, e) for s, e in utterances if e - s >= 10]
    result["gate"] = gate(out_rms, near_any, utterances)

    toggles = meta.get("toggles") or []
    if toggles:
        # Each setting in the order first applied; off first when it is one, as call 3 had it.
        names = sorted(dict.fromkeys(toggle_setting(t) for t in toggles), key=lambda s: s != "off")
        state = np.zeros(n, np.int8) - 1  # -1: before the first toggle, or settling after one
        for i, t in enumerate(toggles):
            start = (t["frame"] + int(TOGGLE_SETTLE_S * RATE)) // FRAME
            end = toggles[i + 1]["frame"] // FRAME if i + 1 < len(toggles) else n
            state[start:end] = names.index(toggle_setting(t))
        result["by_toggle"] = {}
        for value, name in enumerate(names):
            sel = valid & (state == value)
            fo = far_only & sel
            fo_ref = fo & ref_active
            band = ref_band_ratio(ref_al, sel & ref_active)
            result["by_toggle"][name] = {
                "seconds": round(float(sel.sum()) * 0.02, 1),
                "far_only_s": round(float(fo.sum()) * 0.02, 1),
                "ref_dbfs": stat(ref_db[sel & ref_active]),
                "ref_212_243_vs_400_1000_db": band,
                "beyond_echo_db": stat(beyond_db[sel & ref_active]),
                "far_only_out_dbfs": stat(out_db[fo]),
                "far_only_out_loudest_100ms_dbfs": round(float(to_db(loud[fo].max())), 1) if fo.any() else None,
                "far_only_erle_db": stat((mic_db - out_db)[fo_ref]),
                "echo_holds_gate_open_s_per_min": {
                    k: round(v / max(float(fo.sum()) * 0.02, 1e-9) * 60, 1)
                    for k, v in echo_opens_gate(out_rms, fo).items()
                },
                "near_only_out_dbfs": stat(out_db[near_only & sel]),
            }

    # For the ear: the far end on the left, what went to the server on the right.
    m = n * FRAME
    write_wav(run_dir / "call-stereo.wav", np.stack([ref_al[:m], out_al[:m]], axis=1))
    np.savez_compressed(
        run_dir / "frames.npz",
        mic_db=mic_db, ref_db=ref_db, out_db=out_db, near_db=near_db,
        near_only=near_only, double_talk=double_talk, far_only=far_only,
    )
    return result


def summary(result):
    lines = [f"{result['run']}  ({result.get('seconds', 0)} s; AFE {result.get('afe')})"]

    def s(d, key="median"):
        return "-" if not d else f"{d[key]:g}"

    k = result.get("seconds_by_kind")
    if k:
        lines.append(
            f"  seconds: near only {k['near_only']}, double talk {k['double_talk']}, far only {k['far_only']}, "
            f"quiet {k['quiet']}"
        )
        e = result["echo_prediction"]
        lines.append(
            f"  linear echo prediction removes {e['erle_linear_db']} dB (p10..p90 of what is left "
            f"{s(e['beyond_echo_db'], 'p10')}..{s(e['beyond_echo_db'], 'p90')} dB), "
            f"mic floor {result['mic_floor_dbfs']} dBFS, clipped mic samples {result['mic_clipped_samples']}"
        )
        near = result["near_only"]
        lines.append(
            f"  near end alone: mic {s(near['mic_dbfs'])} dBFS, out {s(near['out_dbfs'])} dBFS "
            f"(p10 {s(near['out_dbfs'], 'p10')}, p90 {s(near['out_dbfs'], 'p90')}), "
            f"out RMS {s(near['out_rms'])}, AFE gain {near['afe_gain_db']} dB"
        )
        dt = result.get("double_talk")
        if dt:
            lines.append(
                f"  double talk: near {s(dt['near_est_dbfs'])} over echo {s(dt['echo_est_dbfs'])} dBFS at the mic, "
                f"out {s(dt['out_dbfs'])} dBFS; loss vs alone {dt.get('loss_vs_near_only_db')} dB, "
                f"frames 10 dB down {dt.get('frames_10db_down')}"
            )
        far = result["far_only"]
        lines.append(
            f"  far end only: out {s(far['out_dbfs'])} dBFS, loudest 100 ms {far['out_loudest_100ms_dbfs']}, "
            f"ERLE {s(far['erle_db'])} dB, echo holds the gate open {far['echo_holds_gate_open_s']} s"
        )
        for threshold, g in result["gate"].items():
            lines.append(
                f"  gate {threshold}: near frames above {g['near_frames_above']}, utterances {g['utterances']}, "
                f"never open {g['never_opens']}, open after {s(g['open_after_ms'])} ms"
            )
    for name, t in (result.get("by_toggle") or {}).items():
        lines.append(
            f"  notch {name}: {t['seconds']} s ({t['far_only_s']} far only); ref {s(t['ref_dbfs'])} dBFS, "
            f"212-243 Hz vs 400-1000 Hz {t['ref_212_243_vs_400_1000_db']} dB; beyond linear echo "
            f"{s(t['beyond_echo_db'])} dB; far-only out {s(t['far_only_out_dbfs'])} dBFS (p90 "
            f"{s(t['far_only_out_dbfs'], 'p90')}), loudest 100 ms {t['far_only_out_loudest_100ms_dbfs']}, ERLE "
            f"{s(t['far_only_erle_db'])} dB, echo holds the gate open {t['echo_holds_gate_open_s_per_min']} s/min"
        )
    for note in result["notes"]:
        lines.append(f"  note: {note}")
    return "\n".join(lines)


def save(run_dir, result):
    (Path(run_dir) / "call.json").write_text(json.dumps(result, indent=2) + "\n")
    return summary(result)


def split_sessions(datagrams):
    """The mic stream's datagrams per recording: its packet counter starts at 0 again at each one."""
    sessions = []
    previous = None
    for arrival, data in datagrams:
        if len(data) <= 4:
            continue
        counter = int.from_bytes(data[:4], "big")
        if previous is None or counter < previous - 50 or arrival - sessions[-1][-1][0] > 2.0:
            sessions.append([])
        sessions[-1].append((arrival, data))
        previous = counter
    return sessions


def session_starts(datagrams, gap_s=1.0):
    """The AFE input frames, from the dump's first, at which a recording started again: the dump's
    frame index runs on across recordings, its datagrams pause between them."""
    frames = []
    for arrival, data in datagrams:
        if len(data) >= 16 and data[:4] == b"ICD1" and data[12] == 0:
            frames.append((int.from_bytes(data[8:12], "little"), arrival))
    frames.sort()
    if not frames:
        return []
    first = frames[0][0]
    return [f - first for (f, a), (_, b) in zip(frames[1:], frames) if a - b > gap_s]


def wait(duration, toggle=None, clock=False):
    """Until the duration runs out or an interrupt (SIGINT, or SIGTERM as the caller maps it). With a
    toggle, (period_s, [(setting, apply()), ...]), it applies the settings in turn every period, from
    the first, and answers what it applied as (monotonic time, setting) too.

    With clock, the turns follow the wall clock instead, so a listener can tell them apart by their
    own: from t, the Unix time, the setting is number floor(t / period) mod the count. A period of
    60 s and two settings: the first on even minutes, the second on odd ones."""
    deadline = time.monotonic() + duration
    toggles = []
    turn = 0
    next_toggle = time.monotonic()
    try:
        while time.monotonic() < deadline:
            if toggle and time.monotonic() >= next_toggle:
                if clock:
                    turn = int(time.time() // toggle[0])
                setting, apply = toggle[1][turn % len(toggle[1])]
                apply()
                toggles.append((time.monotonic(), setting))
                turn += 1
                if clock:
                    next_toggle = time.monotonic() + toggle[0] - time.time() % toggle[0]
                else:
                    next_toggle += toggle[0]
            time.sleep(0.1)
        return "duration", toggles
    except KeyboardInterrupt:
        return "interrupt", toggles


# esp-audio-support's AudioPlayer logs every notch change, whoever makes it.
NOTCH_LOG = r"AudioPlayer: Notch (?:at (\S+) Hz, (\S+) dB, Q (\S+)|off)"
# The console's answer to a bare `notch`.
NOTCH_REPLY = r"^(?:Notch at (\S+) Hz, (\S+) dB, Q (\S+)|The notch is off)"


def notch_setting(match):
    """A notch log line's or reply's setting, as the notch command takes it: "223 -15 4", or "off"."""
    if match.group(1) is None:
        return "off"
    return " ".join(f"{float(value):g}" for value in match.groups())


class NotchWatcher:
    """The notch's changes from the device's log, whoever makes them: this run's toggle, or the operator
    switching it by hand at the console. Each is (monotonic time, setting), at the time the bench
    logged the line, the one before the first change from the console's answer at start()."""

    def __init__(self, console):
        self.console = console
        self.changes = []
        self.errors = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="notch-watcher", daemon=True)

    def start(self):
        self._cursor = self.console.log_cursor()
        for text in self.console.run("notch"):
            match = re.search(NOTCH_REPLY, text)
            if match:
                self.changes.append((time.monotonic(), notch_setting(match)))
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=15)

    def _run(self):
        while not self._stop.is_set():
            try:
                answer = self.console._call(
                    "GET", "/log", params={"since": self._cursor, "wait": NOTCH_LOG, "timeout": 5}, timeout=15
                )
            except Exception as error:  # noqa: BLE001 - a wait that times out answers 504
                if "504" not in str(error):
                    self.errors.append(str(error))
                    time.sleep(1)
                continue
            line = answer["match"]
            self._cursor = line["cursor"]
            match = re.search(NOTCH_LOG, line["text"])
            if not match:
                continue
            logged = datetime.datetime.fromisoformat(line["time"].replace("Z", "+00:00")).timestamp()
            self.changes.append((time.monotonic() - (time.time() - logged), notch_setting(match)))


def toggle_frames(datagrams, toggles):
    """Each toggle's AFE input frame, from the dump's first, by the dump's arrival times."""
    pairs = sorted(
        (arrival, int.from_bytes(data[8:12], "little"))
        for arrival, data in datagrams
        if len(data) >= 16 and data[:4] == b"ICD1" and data[12] == 0
    )
    if not pairs:
        return []
    arrivals = np.array([a for a, _ in pairs])
    frames = np.array([f for _, f in pairs], float)
    first = frames[0]
    return [
        {"frame": int(np.interp(t, arrivals, frames) - first), "setting": setting} for t, setting in toggles
    ]


def toggle_setting(toggle):
    """A toggle's setting: "off", or the notch command's arguments; call 3's recording has "on"."""
    if "setting" in toggle:
        return toggle["setting"]
    return "on" if toggle["on"] else "off"
