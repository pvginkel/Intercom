# Bench echo test

Plays a known far-end signal through the bench intercom's speaker and records what its microphone
hears (the AFE dump) and what it would send IntercomServer (its mic stream), so echo-canceller
settings are compared by numbers (docs/audio-quality-plan.md, W1e; used by W2 and W3).

## What it measures

Per run, as a text table and `analysis.json`:

- **ref→mic delay**: the echo path's bulk delay, from an impulse response estimated over the whole
  run from the dump's reference and microphone channels (and a plain cross-correlation beside it).
  The same response gives the echo energy past 64 ms and 128 ms (`aec_filter_length` 4 in VOIP and
  FD mode), next to the estimate's own floor: a tail at the floor is no tail.
- **Echo coupling**: microphone echo power (less the room's noise) over reference power, in dB, per
  burst and overall; the mic's peak and its **clipped samples** (|s| ≥ 32767).
- **Residual echo** in the AFE output (dump) and in the mic stream (UDP 5101), in dBFS, per speech
  burst over 0–0.5 s, 0.5–2 s and 2 s–end, and over the sweep; **ERLE**, mic power over AFE-output
  power, for the same windows. The mean is energy, so one loud leak dominates it: the median 32 ms
  frame (what is always there) and the loudest 100 ms (the leaks) stand beside it. When the stream
  is the AFE output exactly (correlation 1), the table shows that once rather than a copy of each.
- **The sweep by third-octave band** (in `analysis.json`; the table names the band of the lowest
  ERLE and of the highest coupling): a log sweep visits each band in turn, so a resonance or a
  rattle the canceller cannot follow shows as one band.
- **Noise floor** in each silence, from 0.3 s in: mic, AFE output and stream. That is the room, as
  there is no near-end talker.
- **Device counters**: every number in `state` outside `audio_config`, before and after, with the
  delta (`mic_clamped` should match the clipped samples); and the capture's own: stream packets missing or reordered, dump sequence gaps and missing
  frames.

Levels are 20 log10(RMS / 32768). The AFE output is after the echo canceller, the noise suppressor
and the AGC (`main/I2SRecordingDevice.cpp`, `forward_task`), and the mic stream is that output as
sent (`main/Device.cpp`, `send_audio`). So ERLE here is the whole chain's: the AGC's gain counts
against it, and on a low residual NS counts for it.

## Running it

```sh
python3 -m venv /work/scratch/echo-venv
/work/scratch/echo-venv/bin/pip install -r tools/echo-test/requirements.txt
PY=/work/scratch/echo-venv/bin/python

$PY tools/echo-test/echo_test.py selftest                 # synthetic run with known answers
$PY tools/echo-test/echo_test.py run --label baseline     # about 43 s; --volume 0.8 for one run
$PY tools/echo-test/echo_test.py analyze /work/scratch/echo-runs/<dir>
$PY tools/echo-test/echo_test.py compare <dir> <dir>...   # a column per run
```

`run` talks to the device only through its debug console on the bench API (`127.0.0.1:3521`,
the `kubecoder:bench` skill): `state` before; `volume` if asked; `endpoint add <host>:5101`,
`dump <host>:5102`, `recording on`; 1.5 s to settle; the signal; `state` after; then
`recording off`, `dump off`, `endpoint remove` and the old volume, also on an error or interrupt.
It needs `endpoint` and `recording`, and uses `dump` when `help` lists it. Each run lands in
`/work/scratch/echo-runs/<UTC time>-<label>/` with its WAVs (`farend`, `dump-in` mic/ref,
`dump-out`, `mic-stream`, `impulse-response`), `meta.json` (segments, console transcript, states,
capture counts) and the analysis.

The speaker plays out loud on the operator's desk: run it only when they are fine with that.

## Network

- **Out**: the far-end stream to the intercom's UDP 11106, as IntercomServer sends it: 20 ms
  datagrams of a 4-byte big-endian counter and PCM16LE mono at 16 kHz, the first 500 ms ahead of
  real time and paced after that (esp-audio-support's README, "The wire").
- **In**: the LAN cannot route to the pod network, so the intercom reaches this pod only at the
  environment's load-balancer address, `$KUBECODER_ENVIRONMENT_ID.home`, on the UDP ports
  `.kubecoder/config.yaml` publishes: 5101 for the mic stream (counter and PCM, as IntercomServer
  gets it) and 5102 for the AFE dump. The harness binds both on 0.0.0.0 and registers the
  load-balancer address with the device; if a port is busy, it retries for 90 s.
- **The dump's format**: each datagram a 16-byte header, then PCM16LE. Bytes 0–3 `ICD1`; 4–7 uint32
  LE sequence, one counter over both kinds from 0 at `dump` start; 8–11 uint32 LE index of the
  first frame within its kind's stream; 12 kind (0 AFE input, mic and reference interleaved; 1 AFE
  output, mono); 13 channel count; 14–15 zero. Each kind is placed by frame index; the two kinds'
  indices are not comparable, so the analysis lines them up by cross-correlation.

## The far-end signal

`farend.py` builds it, the same every run (33.2 s): 3 s silence, speech A (10.25 s), 2 s silence,
a 3 s log sweep from 100 Hz to 7 kHz at -20 dBFS RMS, 2 s silence, speech B (10.95 s), 2 s silence.
The passages in `signals/` are cut from LibriVox's *Short Story Collection Vol. 076*
(archive.org item `ss076_1812_librivox`, Public Domain Mark): `speech-a.wav` from track 07,
30.25–40.50 s, and `speech-b.wav` from track 17, 24.80–35.75 s; resampled to 16 kHz mono, 10 ms
fades, and gained to -20 LUFS integrated, the level IntercomServer's players send.
