"""A run's numbers: the run directory's format, the alignment of its recordings, and the metrics.

A run directory holds:

- farend.wav     what was sent to the device, 16 kHz mono;
- dump-in.wav    the AFE's input from the dump, stereo: the microphone (left) and the reference (right);
- dump-out.wav   the AFE's output from the dump, mono;
- mic-stream.wav the mic stream on UDP 5101, mono: what IntercomServer would get;
- meta.json      the segments of the far-end signal, the capture's and sender's counts, the console
                 transcript and the device's state before and after;
- analysis.json and analysis.txt, which `analyze` writes.

Every level is dBFS: 20 log10(RMS / 32768), so a full-scale square wave is 0 dBFS and a full-scale sine
-3 dBFS.

The alignment, with the dump: the far-end signal against the dump's reference channel (where it starts
playing), the reference against the microphone (the echo path's bulk delay, from an impulse response
estimated over the whole run), the AFE output against the microphone, and the mic stream against the
AFE output. Each is a cross-correlation over the whole run. Without the dump, the mic stream against
the far-end signal, or, when its residual echo is too faint to correlate, the send and arrival times.
"""

import fnmatch
import json
import math
from pathlib import Path

import numpy as np
from scipy import signal as sps
from scipy.io import wavfile

RATE = 16000
FULL_SCALE = 32768.0
# Each speech burst's windows, in seconds from the burst's start; None is the burst's end.
WINDOWS = [("0-0.5s", 0.0, 0.5), ("0.5-2s", 0.5, 2.0), ("2s-end", 2.0, None)]
# Silences are measured from this long after they start, past the echo's tail and the AFE's release.
SILENCE_SKIP_S = 0.3
# The bulk delay is searched for in this range of lags of the microphone behind the reference.
DELAY_RANGE_S = (-0.05, 0.25)
# A cross-correlation whose peak stands less than this far above its RMS is not trusted.
MIN_PEAK_RATIO = 8.0
MIN_OUT_PEAK_RATIO = 4.0
MIN_OUT_CORRELATION = 0.2
# Frames for the residual's median and peak, which tell a residual that is always there from bursts.
MEDIAN_FRAME = 512
PEAK_FRAME = 1600
# Within 1 dB of full scale.
NEAR_CLIP = 29205
# The filter lengths the impulse response's tail is measured against: aec_filter_length 4 in VOIP
# mode (16 ms frames) and in FD mode (32 ms frames).
TAIL_MARKS_MS = (64, 128)
# The device's playback lead and DMA, for the timing fallback: the stream buffer's lead (200 ms), and
# I2S DMA (90 ms).
PLAYBACK_LATENCY_S = 0.29


# --- The run directory ---------------------------------------------------------------------------------


def write_wav(path, samples):
    wavfile.write(path, RATE, np.ascontiguousarray(samples, dtype=np.int16))


def write_run(run_dir, farend, dump, stream, meta):
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    write_wav(run_dir / "farend.wav", farend)
    if "afe_input" in dump:
        write_wav(run_dir / "dump-in.wav", dump["afe_input"])
    if "afe_output" in dump:
        write_wav(run_dir / "dump-out.wav", dump["afe_output"][:, 0])
    write_wav(run_dir / "mic-stream.wav", stream)
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2, default=_json_default) + "\n")


def _json_default(value):
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    raise TypeError(type(value))


def read_wav(path):
    if not path.exists():
        return None
    rate, samples = wavfile.read(path)
    if rate != RATE:
        raise ValueError(f"{path}: {rate} Hz, not {RATE}")
    return samples.astype(np.float64)


# --- Signal helpers -------------------------------------------------------------------------------------


def power(x):
    return float(np.mean(np.square(x))) if len(x) else math.nan


def db(p):
    if p is None or math.isnan(p):
        return None
    return 10 * math.log10(max(p, 1e-13))


def dbfs(x):
    return db(power(x) / FULL_SCALE**2) if len(x) else None


def ratio_db(a, b):
    if a is None or b is None or math.isnan(a) or math.isnan(b) or b <= 0:
        return None
    return db(max(a, 1e-13) / b)


def take(x, start, end):
    """x[start:end] with what lies outside x left out."""
    start, end = max(0, int(start)), min(len(x), int(end))
    return x[start:end] if end > start else x[:0]


def xcorr(a, b, min_lag=None, max_lag=None):
    """The lag L at which a[n + L] best matches b[n], and how far the peak stands above the rest."""
    c = sps.correlate(a, b, mode="full", method="fft")
    lags = sps.correlation_lags(len(a), len(b), mode="full")
    keep = np.ones(len(lags), bool)
    if min_lag is not None:
        keep &= lags >= min_lag
    if max_lag is not None:
        keep &= lags <= max_lag
    c, lags = c[keep], lags[keep]
    peak = int(np.argmax(np.abs(c)))
    rms = math.sqrt(float(np.mean(np.square(c)))) or 1e-30
    norm = math.sqrt(float(np.sum(np.square(a))) * float(np.sum(np.square(b)))) or 1e-30
    return int(lags[peak]), abs(float(c[peak])) / rms, float(c[peak]) / norm


def impulse_response(ref, mic, n_fft=16384):
    """The echo path's response from ref to mic, from cross-spectra averaged over half-overlapping blocks."""
    window = np.hanning(n_fft)
    sxy = np.zeros(n_fft // 2 + 1, complex)
    sxx = np.zeros(n_fft // 2 + 1)
    for start in range(0, len(ref) - n_fft + 1, n_fft // 2):
        r = np.fft.rfft(window * ref[start : start + n_fft])
        m = np.fft.rfft(window * mic[start : start + n_fft])
        sxy += m * np.conj(r)
        sxx += np.abs(r) ** 2
    if not sxx.any():
        return None
    h = np.fft.irfft(sxy / (sxx + 1e-3 * sxx.max()), n_fft)
    # Negative lags wrap to the end: put lag 0 in the middle.
    return np.roll(h, n_fft // 2), n_fft // 2


# --- The analysis ---------------------------------------------------------------------------------------


def analyze(run_dir):
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text())
    farend = read_wav(run_dir / "farend.wav")
    dump_in = read_wav(run_dir / "dump-in.wav")
    dump_out = read_wav(run_dir / "dump-out.wav")
    stream = read_wav(run_dir / "mic-stream.wav")
    segments = meta["segments"]
    notes = []

    has_dump = dump_in is not None and dump_in.ndim == 2 and len(dump_in) > len(farend) // 2
    result = {"run": run_dir.name, "label": meta.get("label"), "has_dump": has_dump, "notes": notes}
    active = [s for s in segments if s["kind"] != "silence"]
    span = (active[0]["start"], active[-1]["end"])

    offsets = {}
    alignment = {}
    if has_dump:
        mic, ref = dump_in[:, 0], dump_in[:, 1]

        # Where the far-end signal starts playing, on the dump's reference.
        lag, peak_ratio, corr = xcorr(ref, farend)
        alignment["farend_to_ref"] = {"lag": lag, "peak_ratio": peak_ratio, "correlation": corr}
        if peak_ratio < MIN_PEAK_RATIO:
            notes.append("the far-end signal does not correlate with the dump's reference: was it played?")
        offsets["ref"] = lag

        # The echo path: its impulse response over the far-end signal's active span.
        ref_active = take(ref, lag + span[0], lag + span[1])
        mic_active = take(mic, lag + span[0], lag + span[1])
        ir = impulse_response(ref_active, mic_active)
        lo, hi = (int(s * RATE) for s in DELAY_RANGE_S)
        delay_xc, xc_ratio, _ = xcorr(mic_active, ref_active, lo, hi)
        if ir is not None:
            h, zero = ir
            search = np.abs(h[zero + lo : zero + hi + 1])
            delay = int(np.argmax(search)) + lo
            energy = np.square(h)
            total = float(energy[zero + delay - int(0.005 * RATE) : zero + delay + int(0.5 * RATE)].sum())
            tails = {}
            for mark in TAIL_MARKS_MS:
                tails[f"{mark}ms"] = db(
                    float(energy[zero + delay + mark * RATE // 1000 : zero + delay + int(0.5 * RATE)].sum()) / total
                )
            # The estimate's own floor: the acausal lags, where no echo can be, scaled to the tail's length.
            floor_band = energy[zero - int(0.4 * RATE) : zero - int(0.1 * RATE)]
            tails["floor_per_64ms"] = db(float(floor_band.mean()) * (int(0.5 * RATE) - 64 * RATE // 1000) / total)
            alignment["impulse_response"] = {"tail_db": tails}
            write_wav(run_dir / "impulse-response.wav", np.clip(h / max(np.abs(h).max(), 1e-12) * 32000, -32768, 32767))
        else:
            delay = delay_xc
        alignment["ref_to_mic"] = {"delay": delay, "xcorr_delay": delay_xc, "xcorr_peak_ratio": xc_ratio}
        offsets["mic"] = lag + delay

        if dump_out is not None and len(dump_out):
            lag_o, ratio_o, corr_o = xcorr(dump_out, mic, -RATE, RATE)
            alignment["mic_to_afe_output"] = {"lag": lag_o, "peak_ratio": ratio_o, "correlation": corr_o}
            dump_stats = (meta.get("capture") or {}).get("dump") or {}
            if "afe" in meta.get("commands", []) and "afe_input" in dump_stats and "afe_output" in dump_stats:
                # Since the afe command (stage 2), an output frame carries the index of the input frame it
                # was fetched for. The AFE's own latency is not in it: on the bench the output's content
                # trails that index by 96 ms in VC mode (the onset shows it as the correlation does), so
                # the correlation lines them up while it is trusted, and the index only when it is not.
                index_lag = dump_stats["afe_input"]["first_frame"] - dump_stats["afe_output"]["first_frame"]
                alignment["mic_to_afe_output"]["index_lag"] = index_lag
                if ratio_o < MIN_OUT_PEAK_RATIO and corr_o < MIN_OUT_CORRELATION:
                    lag_o = index_lag
                    ratio_o = corr_o = math.inf
                    notes.append("AFE output aligned by frame index: its correlation with the mic is too weak")
                    alignment["mic_to_afe_output"]["lag"] = lag_o
            # The output is the residual and the suppressed noise, so its peak stands lower than the
            # others'; a normalised correlation of 0.2 is still unmistakable.
            if ratio_o < MIN_OUT_PEAK_RATIO and corr_o < MIN_OUT_CORRELATION:
                notes.append(f"AFE output vs mic correlates weakly (peak ratio {ratio_o:.1f}); its windows may be off")
            offsets["out"] = offsets["mic"] + lag_o
        if len(stream) and "out" in offsets:
            lag_s, ratio_s, corr_s = xcorr(stream, dump_out)
            alignment["afe_output_to_stream"] = {"lag": lag_s, "peak_ratio": ratio_s, "correlation": corr_s}
            if ratio_s < MIN_PEAK_RATIO:
                notes.append("the mic stream does not match the dump's AFE output")
            offsets["stream"] = offsets["out"] + lag_s
    elif len(stream):
        notes.append("no dump: the residual is the mic stream's alone, and there is no coupling, delay or ERLE")
        lag, peak_ratio, corr = xcorr(stream, farend)
        alignment["farend_to_stream"] = {"lag": lag, "peak_ratio": peak_ratio, "correlation": corr}
        if peak_ratio >= MIN_PEAK_RATIO:
            offsets["stream"] = lag
        else:
            timed = timing_offset(meta)
            alignment["farend_to_stream"]["timed_lag"] = timed
            if timed is not None:
                offsets["stream"] = timed
                notes.append("the stream's residual is too faint to align by correlation; aligned by timing (±50 ms)")
            else:
                notes.append("the stream cannot be aligned")
    result["offsets"] = offsets
    result["alignment"] = alignment

    signals = {}
    if has_dump:
        signals["mic"] = dump_in[:, 0]
        signals["ref"] = dump_in[:, 1]
        if "out" in offsets:
            signals["out"] = dump_out
    if "stream" in offsets:
        signals["stream"] = stream

    def part(name, start, end):
        """Signal `name` over far-end samples start..end."""
        if name not in signals or name not in offsets:
            return None
        return take(signals[name], offsets[name] + start, offsets[name] + end)

    def level(name, start, end):
        x = part(name, start, end)
        return dbfs(x) if x is not None and len(x) else None

    def pw(name, start, end):
        x = part(name, start, end)
        return power(x) if x is not None and len(x) else math.nan

    lead = next(s for s in segments if s["name"] == "lead")
    quiet = (lead["start"] + int(SILENCE_SKIP_S * RATE), lead["end"])

    # Delay, coupling and clipping, from the dump.
    if has_dump:
        mic = signals["mic"]
        result["delay_ms"] = alignment["ref_to_mic"]["delay"] * 1000 / RATE
        result["delay_xcorr_ms"] = alignment["ref_to_mic"]["xcorr_delay"] * 1000 / RATE
        noise = pw("mic", *quiet)
        coupling = {}
        for s in active + [{"name": "all", "start": span[0], "end": span[1]}]:
            if s["name"] == "all":
                p_mic = np.mean([pw("mic", a["start"], a["end"]) for a in active])
                p_ref = np.mean([pw("ref", a["start"], a["end"]) for a in active])
            else:
                p_mic, p_ref = pw("mic", s["start"], s["end"]), pw("ref", s["start"], s["end"])
            coupling[s["name"]] = {
                "ref_dbfs": db(p_ref / FULL_SCALE**2),
                "mic_dbfs": db(p_mic / FULL_SCALE**2),
                "coupling_db": ratio_db(p_mic - noise, p_ref),
            }
        result["coupling"] = coupling
        clipped = np.abs(mic) >= 32767
        # The far-end signal's span, silences included: the dump's first moments hold the
        # microphone's start-up.
        played = np.abs(part("mic", 0, segments[-1]["end"]))
        result["clipping"] = {
            "clipped_samples": int(clipped.sum()),
            "clipped_while_played": int((played >= 32767).sum()),
            "near_clip_while_played": int((played >= NEAR_CLIP).sum()),
            "clipped_fraction": float(clipped.mean()),
            "mic_peak_dbfs": db(float(played.max()) ** 2 / FULL_SCALE**2),
            "ref_peak_dbfs": db(float(np.max(np.abs(signals["ref"]))) ** 2 / FULL_SCALE**2),
        }

    # The residual echo and ERLE, per speech burst and window, and over the sweep.
    residual = {}
    for s in active:
        windows = WINDOWS if s["kind"] == "speech" else [("all", 0.0, None)]
        for wname, a, b in windows:
            start = s["start"] + int(a * RATE)
            end = s["end"] if b is None else min(s["end"], s["start"] + int(b * RATE))
            p_mic = pw("mic", start, end)
            out = part("out", start, end)
            entry = {
                "mic_dbfs": level("mic", start, end),
                "out_dbfs": level("out", start, end),
                "out_median_dbfs": frame_level(out, MEDIAN_FRAME, np.median),
                "out_peak_dbfs": frame_level(out, PEAK_FRAME, np.max),
                "stream_dbfs": level("stream", start, end),
                "erle_db": ratio_db(p_mic, pw("out", start, end)),
                "erle_stream_db": ratio_db(p_mic, pw("stream", start, end)),
            }
            residual[f"{s['name']}/{wname}"] = entry
    result["residual"] = residual

    # The sweep, band by band: each third-octave band is a stretch of time in a log sweep.
    sweep = next((s for s in segments if s["kind"] == "sweep"), None)
    if sweep and has_dump:
        f0, f1 = sweep.get("f0", 100.0), sweep.get("f1", 7000.0)
        seconds = (sweep["end"] - sweep["start"]) / RATE
        bands = []
        for k in range(-9, 10):
            centre = 1000 * 2 ** (k / 3)
            lo, hi = centre * 2 ** (-1 / 6), centre * 2 ** (1 / 6)
            if lo < f0 or hi > f1:
                continue
            start, end = (sweep["start"] + int(seconds * math.log(f / f0) / math.log(f1 / f0) * RATE) for f in (lo, hi))
            p_mic, p_ref, p_out = pw("mic", start, end), pw("ref", start, end), pw("out", start, end)
            bands.append(
                {
                    "hz": round(centre),
                    "ref_dbfs": db(p_ref / FULL_SCALE**2),
                    "mic_dbfs": db(p_mic / FULL_SCALE**2),
                    "out_dbfs": db(p_out / FULL_SCALE**2),
                    "coupling_db": ratio_db(p_mic, p_ref),
                    "erle_db": ratio_db(p_mic, p_out),
                }
            )
        result["sweep_bands"] = bands

    # The noise floor in the silences: the room, with no near-end talker.
    floor = {}
    for s in segments:
        if s["kind"] != "silence":
            continue
        start = s["start"] + int(SILENCE_SKIP_S * RATE)
        floor[s["name"]] = {name: level(name, start, s["end"]) for name in ("mic", "out", "stream")}
    result["noise_floor"] = floor

    after = [v["out"] for k, v in floor.items() if k != "lead" and v.get("out") is not None]
    result["out_floor_after_speech_dbfs"] = db(float(np.mean([10 ** (x / 10) for x in after]))) if after else None
    result["out_level_dbfs"] = level("out", 0, segments[-1]["end"])
    result["afe"] = meta.get("afe")
    result["fresh"] = meta.get("fresh")
    result["heap_after"] = (meta.get("heap_after") or {}).get("internal_free")
    result["counters"] = counter_deltas(meta.get("state_before"), meta.get("state_after"))
    result["capture"] = meta.get("capture", {})
    return result


def frame_level(x, frame, statistic):
    """The statistic of x's frame powers, in dBFS: np.median for what is always there, np.max for bursts."""
    if x is None or len(x) < frame:
        return None
    n = len(x) // frame
    powers = np.mean(np.square(x[: n * frame].reshape(n, frame)), axis=1)
    return db(float(statistic(powers)) / FULL_SCALE**2)


def timing_offset(meta):
    """Where the far-end signal starts in the mic stream, from the send and arrival times."""
    sender = meta.get("sender") or {}
    capture = (meta.get("capture") or {}).get("stream") or {}
    if not sender.get("first_send") or not capture.get("first_arrival"):
        return None
    packet_s = capture.get("packet_bytes", 0) / 2 / RATE
    plays = sender["first_send"] + PLAYBACK_LATENCY_S
    stream_start = capture["first_arrival"] - packet_s
    return int(round((plays - stream_start) * RATE))


def flatten(state, prefix=""):
    out = {}
    for key, value in (state or {}).items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            if key == "audio_config":
                continue
            out.update(flatten(value, path + "."))
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            out[path] = value
    return out


def counter_deltas(before, after):
    before, after = flatten(before), flatten(after)
    deltas = {}
    for key in sorted(set(before) | set(after)):
        if key == "volume":
            continue
        b, a = before.get(key), after.get(key)
        deltas[key] = {"before": b, "after": a, "delta": (a - b) if a is not None and b is not None else None}
    return deltas


# --- Tables ---------------------------------------------------------------------------------------------


def rows(result):
    """The table's rows, as (key, label, value, format)."""
    r = []

    def add(key, label, value, fmt="{:.1f}"):
        r.append((key, label, value, fmt))

    afe = result.get("afe") or {}
    if afe:
        add("afe", "AFE settings", afe_summary(afe), "{}")
        add("fresh", "fresh canceller", "yes" if result.get("fresh") else "no", "{}")
    add("has_dump", "AFE dump", "yes" if result.get("has_dump") else "no", "{}")
    try:
        bits = int(afe.get("mic_gain_bits", 3))
    except ValueError:
        bits = 3
    # Each bit less before the AFE is 6 dB lower, for the near-end talker as for the echo.
    to_bits_3 = 20 * math.log10(2) * (3 - bits)
    if result.get("has_dump"):
        ir = result["alignment"].get("impulse_response", {}).get("tail_db", {})
        add("delay_ms", "ref->mic delay, impulse response (ms)", result.get("delay_ms"), "{:.2f}")
        add("delay_xcorr_ms", "ref->mic delay, cross-correlation (ms)", result.get("delay_xcorr_ms"), "{:.2f}")
        for mark in TAIL_MARKS_MS:
            add(f"ir_tail_{mark}", f"echo energy past {mark} ms (dB of total)", ir.get(f"{mark}ms"))
        add("ir_floor", "  estimate's floor, same length (dB)", ir.get("floor_per_64ms"))
        coupling = result.get("coupling", {})
        for name in ("all", "speech_a", "sweep", "speech_b"):
            c = coupling.get(name, {})
            add(f"coupling/{name}", f"echo coupling, {name} (dB)", c.get("coupling_db"))
        add("ref_dbfs", "reference level, active (dBFS)", coupling.get("all", {}).get("ref_dbfs"))
        add("mic_dbfs", "mic level, active (dBFS)", coupling.get("all", {}).get("mic_dbfs"))
        clip = result.get("clipping", {})
        add("mic_peak", "mic peak while played (dBFS)", clip.get("mic_peak_dbfs"))
        add("clipped", "clipped mic samples while played", clip.get("clipped_while_played"), "{:d}")
        add("near_clip", "  mic samples within 1 dB of clipping", clip.get("near_clip_while_played"), "{:d}")
    # With the dump, the stream is the AFE output as sent: one row says so, rather than a copy of each.
    stream_alignment = result.get("alignment", {}).get("afe_output_to_stream", {})
    stream_is_out = stream_alignment.get("correlation", 0) > 0.999
    if stream_is_out:
        add("stream_is_out", "5101 stream = AFE out (correlation)", stream_alignment["correlation"], "{:.4f}")
    add("out_level", "AFE out level, whole signal (dBFS)", result.get("out_level_dbfs"))
    for key, entry in result.get("residual", {}).items():
        add(f"residual/{key}/out", f"residual {key}, AFE out (dBFS)", entry.get("out_dbfs"))
        if bits != 3 and entry.get("out_dbfs") is not None:
            add(f"residual/{key}/bits3", f"  referred to mic_gain_bits 3 (dBFS)", entry["out_dbfs"] + to_bits_3)
        add(f"residual/{key}/median", f"  median 32 ms frame (dBFS)", entry.get("out_median_dbfs"))
        add(f"residual/{key}/peak", f"  loudest 100 ms (dBFS)", entry.get("out_peak_dbfs"))
        if not stream_is_out:
            add(f"residual/{key}/stream", f"residual {key}, 5101 (dBFS)", entry.get("stream_dbfs"))
        add(f"residual/{key}/erle", f"ERLE {key} (dB)", entry.get("erle_db"))
    bands = [b for b in result.get("sweep_bands", []) if b.get("erle_db") is not None]
    if bands:
        worst = min(bands, key=lambda b: b["erle_db"])
        loudest = max(bands, key=lambda b: b["coupling_db"] if b["coupling_db"] is not None else -999)
        add("sweep/worst_erle_hz", "sweep: band of the lowest ERLE (Hz)", worst["hz"], "{:d}")
        add("sweep/worst_erle", "  its ERLE (dB)", worst["erle_db"])
        add("sweep/max_coupling_hz", "sweep: band of the highest coupling (Hz)", loudest["hz"], "{:d}")
        add("sweep/max_coupling", "  its coupling (dB)", loudest["coupling_db"])
        for band in bands:
            if band["hz"] == 250:
                add("sweep/250/out", "sweep 250 Hz band, AFE out (dBFS)", band["out_dbfs"])
                add("sweep/250/coupling", "  coupling (dB)", band["coupling_db"])
                add("sweep/250/erle", "  ERLE (dB)", band["erle_db"])
    for name, entry in result.get("noise_floor", {}).items():
        for source in ("mic", "out") if stream_is_out else ("mic", "out", "stream"):
            add(f"floor/{name}/{source}", f"noise floor {name}, {source} (dBFS)", entry.get(source))
    add("floor/after_speech/out", "noise floor after speech, out (dBFS)", result.get("out_floor_after_speech_dbfs"))
    if result.get("heap_after") is not None:
        add("heap_after", "internal heap free after (bytes)", result["heap_after"], "{:d}")
    for key, entry in result.get("capture", {}).items():
        if key == "stream":
            add("capture/stream/missing", "5101 packets missing", entry.get("missing"), "{:d}")
            add("capture/stream/reordered", "5101 packets reordered", entry.get("reordered"), "{:d}")
        elif key == "dump":
            seq = entry.get("sequence", {})
            add("capture/dump/seq_missing", "dump datagrams missing (sequence)", seq.get("missing"), "{:d}")
            add("capture/dump/seq_gaps", "dump sequence gaps", seq.get("gaps"), "{:d}")
            for kind in ("afe_input", "afe_output"):
                add(f"capture/dump/{kind}", f"dump {kind} frames missing", entry.get(kind, {}).get("missing_frames"), "{:d}")
    for key, entry in result.get("counters", {}).items():
        if entry.get("delta") is not None:
            add(f"counter/{key}", f"device {key} (delta)", entry["delta"], "{:g}")
    return r


def afe_summary(afe):
    """The AFE's settings in one cell, such as vc/aggr/f4 ns agc9/-3 lin1 bits3."""
    parts = [f"{afe.get('type', '?')}/{afe.get('nlp', '?')}/f{afe.get('filter', '?')}"]
    parts.append("ns" if afe.get("ns") == "on" else "no-ns")
    agc = f"agc{afe.get('agc_gain', '?')}/-{afe.get('agc_target', '?')}" if afe.get("agc") == "on" else "no-agc"
    parts.append(agc)
    linear = afe.get("linear_gain", "1")
    if linear not in ("1", "1.00", "1.0"):
        parts.append(f"lin{linear}")
    parts.append(f"bits{afe.get('mic_gain_bits', '?')}")
    return " ".join(parts)


def format_value(value, fmt):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "-"
    try:
        return fmt.format(value)
    except (ValueError, TypeError):
        return str(value)


def table(results, only=None):
    """One table, a column per result; with `only`, the rows whose key matches one of its globs."""
    columns = [{key: (label, format_value(value, fmt)) for key, label, value, fmt in rows(r)} for r in results]
    # The union of the rows, each new one placed after the row it follows in its own result.
    order = []
    for r in results:
        previous = None
        for key, *_ in rows(r):
            if not only or any(fnmatch.fnmatch(key, glob) for glob in only):
                if key not in order:
                    order.insert(order.index(previous) + 1 if previous in order else len(order), key)
                previous = key
    labels = {}
    for column in columns:
        for key, (label, _) in column.items():
            labels.setdefault(key, label)
    headers = [r.get("label") or r["run"] for r in results]
    width = max(len(labels[k]) for k in order) + 2
    widths = [max([10, len(h)] + [len(cell) for _, cell in column.values()]) + 2 for h, column in zip(headers, columns)]
    lines = ["".ljust(width) + "".join(h.rjust(w) for h, w in zip(headers, widths))]
    for key in order:
        cells = [column.get(key, (None, ""))[1] for column in columns]
        lines.append(labels[key].ljust(width) + "".join(c.rjust(w) for c, w in zip(cells, widths)))
    for r in results:
        for note in r.get("notes", []):
            lines.append(f"note ({r.get('label') or r['run']}): {note}")
    return "\n".join(lines)


def save(run_dir, result):
    run_dir = Path(run_dir)
    (run_dir / "analysis.json").write_text(json.dumps(result, indent=2, default=_json_default) + "\n")
    text = table([result])
    (run_dir / "analysis.txt").write_text(text + "\n")
    return text
