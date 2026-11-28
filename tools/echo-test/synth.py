"""A synthetic run with known answers, through the same reassembly and analysis as a real one.

The device is modelled: the far-end signal plays at a known volume and start; the echo path is a known
delay and a decaying tail at a known coupling; the AFE's output is the echo scaled by a residual that
starts at 0 dB at each burst and decays to -25 dB, plus suppressed noise, all lifted 6 dB by an AGC, and
lags the input by a frame. The dump's datagrams and the mic stream's packets are built in their wire
formats, with some lost and some reordered, and reassembled by capture.py.
"""

import math
import tempfile
from pathlib import Path

import numpy as np
from scipy import signal as sps

import analysis
import capture
import farend

RATE = farend.RATE
VOLUME_DB = -16.8
DELAY = 40  # 2.5 ms
COUPLING_GAIN_DB = 8.0
NOISE_DBFS = -65.0
LEAD_IN = int(1.5 * RATE) + 123
OUT_LAG = 256
STREAM_LAG = 300
CLIPPED = 5
RESIDUAL_FLOOR_DB = -25.0
RESIDUAL_TAU_S = 0.3
AGC_DB = 6.0
NS_DB = -10.0


def dump_datagrams(kind, samples, frames_per_datagram, sequence):
    channels = samples.shape[1]
    out = []
    for first in range(0, len(samples), frames_per_datagram):
        chunk = samples[first : first + frames_per_datagram]
        header = capture.DUMP_HEADER.pack(capture.DUMP_MAGIC, 0, first, kind, channels, 0)
        out.append([first / RATE, header, chunk.astype("<i2").tobytes()])
    return out


def make_run(run_dir, seed=1):
    rng = np.random.default_rng(seed)
    x, segments = farend.build()
    xf = x.astype(np.float64)
    total = LEAD_IN + len(x) + RATE

    ref = np.zeros(total)
    ref[LEAD_IN : LEAD_IN + len(x)] = xf * 10 ** (VOLUME_DB / 20)
    ref = np.round(ref)

    h = np.zeros(int(0.2 * RATE))
    h[DELAY] = 1.0
    n = np.arange(len(h) - DELAY - 1)
    h[DELAY + 1 :] = 0.15 * rng.standard_normal(len(n)) * np.exp(-n / (0.02 * RATE))
    echo = sps.lfilter(h, 1, ref) * 10 ** (COUPLING_GAIN_DB / 20)
    noise = rng.standard_normal(total) * 32768 * 10 ** (NOISE_DBFS / 20)
    mic = np.clip(np.round(echo + noise), -32768, 32767)
    quiet = segments[2]  # gap_1
    clip_at = LEAD_IN + quiet["start"] + RATE // 2 + np.arange(CLIPPED) * 100
    mic[clip_at] = 32767

    # The residual: 0 dB at each active segment's start, decaying to the floor.
    gain = np.full(total, 10 ** (RESIDUAL_FLOOR_DB / 20))
    for s in segments:
        if s["kind"] == "silence":
            continue
        start = LEAD_IN + s["start"] + DELAY
        t = np.arange(s["end"] - s["start"]) / RATE
        gain[start : start + len(t)] = np.maximum(np.exp(-t / RESIDUAL_TAU_S), 10 ** (RESIDUAL_FLOOR_DB / 20))
    out = (echo * gain + noise * 10 ** (NS_DB / 20)) * 10 ** (AGC_DB / 20)
    out = np.clip(np.round(out), -32768, 32767)
    dump_out = np.concatenate([np.zeros(OUT_LAG), out])[:total]
    stream = np.concatenate([np.zeros(STREAM_LAG), dump_out])[: total - 512]

    # The wire: the dump, interleaved in time, two datagrams lost and two swapped.
    datagrams = dump_datagrams(0, np.stack([mic, ref], axis=1), 256, 0) + dump_datagrams(
        1, dump_out[:, None], 512, 0
    )
    datagrams.sort(key=lambda d: d[0])
    for sequence, d in enumerate(datagrams):
        d[1] = capture.DUMP_HEADER.pack(capture.DUMP_MAGIC, sequence, *capture.DUMP_HEADER.unpack(d[1])[2:])
    wire = [(t, header + pcm) for t, header, pcm in datagrams]
    lost = {len(wire) // 3, 2 * len(wire) // 3}
    wire = [d for i, d in enumerate(wire) if i not in lost]
    wire[100], wire[101] = wire[101], wire[100]
    dump, dump_stats = capture.reassemble_dump(wire)

    # The mic stream: 512 samples a packet, one lost and one reordered.
    packets = []
    for counter, first in enumerate(range(0, len(stream) - 511, 512)):
        packets.append((counter / 31.25, counter.to_bytes(4, "big") + stream[first : first + 512].astype("<i2").tobytes()))
    del packets[400]
    packets[600], packets[601] = packets[601], packets[600]
    stream_pcm, stream_stats = capture.reassemble_stream(packets)

    meta = {
        "label": "synthetic",
        "segments": segments,
        "capture": {"stream": stream_stats, "dump": dump_stats},
        "state_before": {"audio_stats": {"underruns": 0, "mic_clamped": 10}},
        "state_after": {"audio_stats": {"underruns": 0, "mic_clamped": 15}},
    }
    analysis.write_run(run_dir, x, dump, stream_pcm, meta)

    # The answers, from the model's own parts.
    def pw(a, start, end):
        return float(np.mean(np.square(a[start:end])))

    active = [s for s in segments if s["kind"] != "silence"]
    p_echo = np.mean([pw(echo, LEAD_IN + s["start"] + DELAY, LEAD_IN + s["end"] + DELAY) for s in active])
    p_ref = np.mean([pw(ref, LEAD_IN + s["start"], LEAD_IN + s["end"]) for s in active])
    speech_b = next(s for s in segments if s["name"] == "speech_b")
    a, b = LEAD_IN + speech_b["start"] + DELAY + 2 * RATE, LEAD_IN + speech_b["end"] + DELAY
    first = (LEAD_IN + speech_b["start"] + DELAY, LEAD_IN + speech_b["start"] + DELAY + RATE // 2)
    return {
        "delay_ms": DELAY * 1000 / RATE,
        "coupling_db": 10 * math.log10(p_echo / p_ref),
        "erle_late_db": 10 * math.log10(pw(mic, a, b) / pw(out, a, b)),
        "erle_first_db": 10 * math.log10(pw(mic, *first) / pw(out, *first)),
        "mic_floor_dbfs": NOISE_DBFS,
        "clipped": CLIPPED,
        "seq_missing": 2,
        "stream_missing": 1,
    }


def selftest():
    with tempfile.TemporaryDirectory() as tmp:
        run_dir = Path(tmp) / "synthetic"
        expected = make_run(run_dir)
        result = analysis.analyze(run_dir)
        print(analysis.save(run_dir, result))
    got = {
        "delay_ms": result["delay_ms"],
        "coupling_db": result["coupling"]["all"]["coupling_db"],
        "erle_late_db": result["residual"]["speech_b/2s-end"]["erle_db"],
        "erle_first_db": result["residual"]["speech_b/0-0.5s"]["erle_db"],
        "mic_floor_dbfs": result["noise_floor"]["lead"]["mic"],
        "clipped": result["clipping"]["clipped_while_played"],
        "seq_missing": result["capture"]["dump"]["sequence"]["missing"],
        "stream_missing": result["capture"]["stream"]["missing"],
    }
    tolerance = {"delay_ms": 0.07, "coupling_db": 0.5, "erle_late_db": 0.5, "erle_first_db": 0.5, "mic_floor_dbfs": 0.5}
    ok = True
    print()
    for key, want in expected.items():
        have = got[key]
        good = have is not None and abs(have - want) <= tolerance.get(key, 0)
        ok &= good
        print(f"{'ok  ' if good else 'FAIL'} {key}: expected {want:.2f}, got {have if have is None else round(have, 2)}")
    stream_aligned = result["alignment"]["afe_output_to_stream"]["lag"] == STREAM_LAG
    out_aligned = result["alignment"]["mic_to_afe_output"]["lag"] == OUT_LAG
    print(f"{'ok  ' if stream_aligned else 'FAIL'} stream lag {result['alignment']['afe_output_to_stream']['lag']} (expected {STREAM_LAG})")
    print(f"{'ok  ' if out_aligned else 'FAIL'} AFE output lag {result['alignment']['mic_to_afe_output']['lag']} (expected {OUT_LAG})")
    ok &= stream_aligned and out_aligned
    print("selftest passed" if ok else "selftest FAILED")
    return ok
