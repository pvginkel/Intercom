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

## Recording a real call: `listen`

```sh
$PY tools/echo-test/echo_test.py listen --label call1 [--afe mic_gain_bits=3] \
    [--toggle-notch '223 -15 4' [--toggle-notch '223 -10 6'] --toggle-s 15 [--toggle-clock]]
                                                    # until Ctrl-C or SIGTERM, 900 s at most
$PY tools/echo-test/echo_test.py notch 223 -10 6    # or off; nothing shows it
$PY tools/echo-test/echo_test.py analyze-call /work/scratch/echo-runs/<dir>
```

`listen` plays nothing. It adds this pod as an extra mic endpoint and turns the dump on, and
leaves recording, the volume and the far end to a real call: IntercomServer starts and stops
recording, ChatGPT or another intercom is the far end, and the operator talks at the bench
intercom. `--afe` takes `mic_gain_bits` only, as anything else would recreate the AFE in the
middle of the call.

The player's notch (the `notch` console command, until the next boot) can change during the
call, and the analysis reports each setting apart. `listen` reads the changes from the device
log, whoever makes them, and turns the notch off at the end. Two ways to change it:

- **By hand, so the listener knows which setting plays:** the `notch` subcommand, run beside
  `listen`, for example as one-word shortcuts the operator types as `! na` in Claude Code.
- **By the run:** `--toggle-notch` switches between one setting and off every `--toggle-s`, or
  between the settings given, when there are several. `--toggle-clock` puts the switches on the
  wall clock's multiples of `--toggle-s`, so that with 60 and two settings the first plays on
  even minutes.

With no known far-end signal, `analyze-call` sorts each 20 ms frame into near end only, double
talk, far end only or quiet, by the reference and an offline linear echo prediction (`listen.py`
has the rules). It reports:

- the near end's level on the way out, and how often it clears the server's mic gate (1500, and
  slice 006's 500);
- the leftover echo, its ERLE, and how long it alone holds the gate open;
- with the notch changed during the call, the same per setting, and the reference's 212–243 Hz
  band, where the notch shows.

`call-stereo.wav` has the far end on the left and what went to the server on the right; some
players swap the two, Audacity does not. The double-talk loss it reports is not reliable while
the case's nonlinear echo dominates the mic: listen to the right channel instead. The mic
stream's packets are 32 ms in FD mode, the gate's estimate runs on 20 ms frames.

## The start of the mic stream: `onset`

Every call's mic stream opens with artefacts: a thump (a step to about -2.6 dBFS, mostly below
100 Hz), a short pop with a 1–2 kHz ring, a second step on the first recording after a boot, and a
chunk of the previous recording's tail. `onset` records many recording starts and measures each in
three places, the mic stream as sent, the AFE's input mic and its output (the dump), so an artefact
shows whether the mic's own samples carry it or the AFE makes it, and a fix is measured before and
after. It plays nothing.

```sh
$PY tools/echo-test/onset.py selftest                     # synthetic run with known answers
$PY tools/echo-test/onset.py run --label before --reset   # 10 recordings of 3 s, 5 s apart
$PY tools/echo-test/onset.py run --label gain2 --pre 'afe mic_gain_bits 2' --each 'afe reset'
$PY tools/echo-test/onset.py analyze /work/scratch/onset-runs/<dir>
$PY tools/echo-test/onset.py compare <dir> <dir>...
```

`run` keeps UDP 5101 and 5102 bound for the whole run, and through the console sends: `state`;
`endpoint add <host>:5101` and `dump <host>:5102`; each `--pre`; then per cycle each `--each`,
`recording on`, `--on` seconds (3), `recording off`, `--off` seconds (2; 0.3 at least, as a faster
toggle races the firmware's read task); then each `--post` and `state`. `--reset` resets the board
first, waits for `Startup complete` and then `--settle` seconds (5). A `restart` command, or an
`audio` change that restarts the device, is waited out the same way, and the endpoint and the dump
are set again. The teardown (`recording off`, `dump off`, `endpoint remove`) also runs on an error,
Ctrl-C or SIGTERM, and what was recorded is saved.

A recording's window runs from its `recording on` to the next one's, by arrival time. In it the
stream is placed by its counter from 0, each packet at its own length; the dump by frame index.
A run lands in `/work/scratch/onset-runs/<UTC time>-<label>/`: per recording `rec-k-stream.wav`,
`rec-k-dump-in.wav` (mic, reference), which ends with the 256 ms of silence the firmware flushes
the AFE with after a recording, and `rec-k-dump-out.wav`, which starts with what the AFE made from
before the recording and the firmware drops; `serial.log`, the device's lines over
the run in the bench log's format; `meta.json`, with each recording's on and off times and log
cursors, its first dump frames and its packet counts and losses, the arguments, the states and the
console transcript.

The table has a row per recording. A cell `a/b/c` is the stream, the AFE's input mic and its
output; times count from each one's first sample, dump-out's from the recording's first input frame
as dump-in's do.

- **rst**: the first recording after a boot: a boot in the log since the previous `recording on`,
  or, for the first, `--reset` or no `Starting recorder` in the bench log since the last boot. `?`
  when the log cannot tell.
- **drop**: what the firmware's `Dropped the first N ms of the AFE's output` line says (before
  `dbfe9e6`: `Dropped the previous recording's last N ms`).
- **onset ms**: where |x| first reaches half the first 200 ms's peak; none when that is under
  -20 dBFS. **step dBFS**: the mean of the first 100 ms. **peak dBFS@s**: the first 1.5 s's
  loudest sample.
- **decay s**: from when the 10 ms RMS stays below -36 dBFS; `>1.5` if not in the first 1.5 s.
  **LF%**: the energy below 100 Hz, of the first 0.5 s.
- **pops n@s**: 3 ms windows of the first 1.5 s above -12 dBFS and 20 dB over the median window of
  the ±100 ms around; windows within 20 ms are one pop. The count and the first's time;
  `analysis.json` has each one's peak and the 1–2 kHz share of the 20 ms after it, its ring.
- **step2 s:size**: the first jump of the 20 ms moving mean by 6000 or more after 0.2 s.
- **steady**: the median 32 ms RMS from 1.5 s on, dBFS.
- **D xc/on ms**: the AFE's delay, from a cross-correlation of the dump's mic and output, and from
  the gap between their onsets.
- **st@out**: where the stream's first sample sits in dump-out, matched by content, from the
  recording's first input frame: 0 when the firmware drops exactly what the AFE held back.
- **stale ms(dBFS)**: D less st@out, the start of the stream that came from input before the
  recording, and its level: the previous recording's tail, or a fresh AFE's silence after a boot.
- **miss**: stream packets missing.

`compare` prints per run the median and range of each number, first recordings after a boot apart
from later ones; `[n/m]` where only n of the m recordings have one. `analysis.json` also has each
signal's 5 ms envelope over the first 1.5 s.

## Real calls: `onset session`

A call's stream carries a pop of about 3 ms, 0.24–0.89 s in, that may be the button's release;
the firmware's click blanker is to remove it. `session` records real ChatGPT calls on the bench
intercom with the blanker off and on in turn, and `analyze-session` measures each call at the
release the firmware logs, so it shows whether the pop sits at the release, whether the blanker
removes it, and whether the speech at the call's start comes through whole. It plays nothing and
starts no recording: IntercomServer starts and stops each call's recording over MQTT.

```sh
$PY tools/echo-test/onset.py session --label blanker [--calls 6] [--max-hours 8] [--first-click off]
$PY tools/echo-test/onset.py analyze-session /work/scratch/onset-runs/<dir>
```

It waits for the operator's calls, for hours if need be, so it runs detached and asks nothing. It
stops itself at `--max-hours`, and `timeout` is the backstop:

```sh
cd /work/Intercom && nohup setsid timeout -k 60 8.5h /work/scratch/echo-venv/bin/python \
    tools/echo-test/onset.py session --label blanker \
    > /work/scratch/onset-runs/blanker.out 2>&1 < /dev/null &
tail -f /work/scratch/onset-runs/*-blanker/session.log
```

`session` needs the `click` console command, and keeps UDP 5101 and 5102 bound throughout, so
`run`, `listen` and the echo test cannot have them meanwhile. It sends `state`,
`endpoint add <host>:5101`, `dump <host>:5102` and `click <--first-click>` (off), reading `click`
back after each change. Then it reads the bench's serial log every 0.5 s for I2SRecordingDevice's
`Starting recorder` and `Stopping recorder`, and each recording between the two is a call. A
call's window runs from 1 s before its start line's bench time until the datagrams have stopped
for 1 s after its stop line (10 s at most). In it the stream is placed by its counter from 0 and
the dump by frame index, as in `run`. A recording under 1.5 s is a mis-press: `session.log` and
`meta.json` have it, but it does not count. After each call the blanker flips, so the calls
alternate; a mis-press leaves it as it was.

A boot (the ROM's banner) ends the call in progress. `Startup complete` and `--settle` seconds
(5) later, the session sets the endpoint, the dump and the blanker again. A bench that stops
answering, or a console line the device refuses, is tried again until it works. The session ends
after `--calls` calls (6) or `--max-hours` (8; a call in progress gets 10 more minutes), or on
SIGTERM or Ctrl-C. However it ends, it saves the call in progress and sends `dump off`,
`endpoint remove` and `click on`.

Each call is written when it ends, to `/work/scratch/onset-runs/<UTC time>-<label>/`:
`call-k-stream.wav`, `call-k-dump-in.wav` (mic, reference), `call-k-dump-out.wav`,
`call-k-serial.log` (the device's lines from 10 s before its start), and its entry in `meta.json`:
times, log cursors, the blanker's state, packet counts and the firmware's lines, parsed.
`serial.log` has every line the session read, `session.log` what it did, and
`session-analysis.json` the analysis, which runs after each call and at the end.

The table has a row per call. A cell `a/b` is the stream and the AFE's input mic (dump-in). The
blanker works before the AFE and the dump's input, so with the blanker off dump-in has the click's
level before the AFE, and with it on both are blanked. Frames count from the recording's first
frame, the stream's first sample, as the firmware logs them (`main/ClickBlanker.h`).

- **click**: the blanker's state in the call.
- **rel ms**, **held**, **blank**, **fw P**: the release that opened the call (the first
  `Button released` before any press) as the firmware logs it: its time, how long the button was
  held, whether it was blanked, and its peak.
- **pre ms**: where the firmware found that release's pre-click, the smaller click before the
  contact opens, as its `Button release's pre-click` line says; `-` when it found none or did not
  look, as with the blanker off. The call's `pre_click` in `session-analysis.json` has the line
  whole.
- **win dBFS**: the peak from 10 ms before the release to 60 ms after it. **1-2k%**: that
  window's energy at 1–2 kHz, where the pop rings. **around**: the peak of the ±300 ms around the
  release, outside the window. A release that stands out of the speech around it is the pop.
- **pops s**: the pops of the first 2 s, found as `analyze` finds them; `*` marks one within
  60 ms of the release.
- **step dBFS**, **onset ms**: the thump's numbers, as in `analyze`.
- **floor**: the median 32 ms RMS of the call's quietest second. **speech ms**: where the 10 ms
  RMS first rises 15 dB above it.
- **drop**: what the firmware's `Dropped the first N ms` line says.

Under the table, each call's first 100 ms as 10 ms RMS follows; speech that comes through whole is
level from the first one. Each call's hang-up press and release follow too, as logged. Last, per
blanker state: in how many calls the stream has a pop at the release, and the median of the
window's peak over its surroundings.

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
