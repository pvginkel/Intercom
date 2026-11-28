"""The far-end signal: what the echo test plays through the intercom's speaker.

Silence, a speech passage, silence, a log sweep, silence, a second speech passage and a silent tail,
at 16 kHz. The passages are the two WAVs in signals/ (public domain, about -20 LUFS, the level
IntercomServer's players send); the sweep is generated. The same inputs make the same samples, so
every run plays an identical signal and runs compare.
"""

from pathlib import Path

import numpy as np
from scipy.io import wavfile

RATE = 16000
SIGNALS = Path(__file__).resolve().parent / "signals"

LEAD_S = 3.0
GAP_S = 2.0
TAIL_S = 2.0
SWEEP_S = 3.0
SWEEP_F0 = 100.0
SWEEP_F1 = 7000.0
# The sweep's RMS level, near the passages' loudness: -20 dBFS RMS is a -17 dBFS peak.
SWEEP_RMS_DBFS = -20.0
FADE_S = 0.01


def read_speech(name):
    rate, samples = wavfile.read(SIGNALS / name)
    if rate != RATE or samples.dtype != np.int16 or samples.ndim != 1:
        raise ValueError(f"{name}: needs mono int16 at {RATE} Hz")
    return samples.astype(np.float64) / 32768.0


def log_sweep(seconds, f0, f1, rms_dbfs):
    """An exponential sine sweep from f0 to f1, faded at its ends."""
    t = np.arange(int(seconds * RATE)) / RATE
    k = np.log(f1 / f0)
    phase = 2 * np.pi * f0 * seconds / k * (np.exp(t * k / seconds) - 1)
    sweep = np.sqrt(2) * 10 ** (rms_dbfs / 20) * np.sin(phase)
    fade = int(FADE_S * RATE)
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(fade) / fade)
    sweep[:fade] *= ramp
    sweep[-fade:] *= ramp[::-1]
    return sweep


def build():
    """The signal as int16, and its segments as dicts of name, kind, start and end (samples)."""
    parts = [
        ("lead", "silence", np.zeros(int(LEAD_S * RATE))),
        ("speech_a", "speech", read_speech("speech-a.wav")),
        ("gap_1", "silence", np.zeros(int(GAP_S * RATE))),
        ("sweep", "sweep", log_sweep(SWEEP_S, SWEEP_F0, SWEEP_F1, SWEEP_RMS_DBFS)),
        ("gap_2", "silence", np.zeros(int(GAP_S * RATE))),
        ("speech_b", "speech", read_speech("speech-b.wav")),
        ("tail", "silence", np.zeros(int(TAIL_S * RATE))),
    ]
    segments = []
    position = 0
    for name, kind, samples in parts:
        segment = {"name": name, "kind": kind, "start": position, "end": position + len(samples)}
        if kind == "sweep":
            segment.update({"f0": SWEEP_F0, "f1": SWEEP_F1})
        segments.append(segment)
        position += len(samples)
    signal = np.concatenate([samples for _, _, samples in parts])
    pcm = np.clip(np.round(signal * 32767), -32768, 32767).astype(np.int16)
    return pcm, segments
