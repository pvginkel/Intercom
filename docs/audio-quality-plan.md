---
issue: ICOM-7
---

# Audio quality plan

Written 2026-11-28 from a fresh review of the firmware, esp-audio-support, esp-sr 2.4.6 and
IntercomServer. It replaces the "Recommended order of work" of
[audio-pipeline-review](audio-pipeline-review/README.md) (R0–R5 done there) and the branch
`origin/proposed-audio-improvements`, most of which esp-audio-support has superseded.

**The plan in one paragraph.** Measure first: build a bench echo test that plays a known signal
through the bench intercom and records both what its microphone hears and what the AFE sends out,
so every change below is judged by numbers rather than by ear. Then, in order of expected effect:
switch the echo canceller from VOIP mode to full-duplex (FD) mode with its residual-echo
suppressor on, and stop the AGC from lifting the leftover echo (symptoms 1 and 2); lower the
microphone gain if the test shows clipping (2 and 3); and, server-side, lower IntercomServer's
ChatGPT mic gate, which today throws away quiet speech (3). Release only after a bench OTA check.

## Where it stands (2026-12-04)

**Released (W10, 2026-11-29 17:16 UTC).** esp-libs `2378e24` and Intercom `676abb5` are
pushed. Firmware/Intercom #97 released `676abb5`, and every intercom with OTA on runs it: FD
with `aggr`, the volume cap and the notch at 223 Hz, −10 dB, Q 6. Since then only the main
task's stack at 8192 (`5548068`), docs and environment files went out, through `f5c2f21`
(Firmware/Intercom #100, 2026-12-04).

**Released (W12, 2026-12-04 20:37 UTC).** The start of a call: `f560133` to `917632c` and
this plan's update, pushed after the bench OTA check on `917632c`. Firmware/Intercom #101
released `a7c8464`. Within a minute 8 of the 9 v2 intercoms with OTA on had installed it and
reached `Startup complete` (intercom_3, 4, 5, 7, 9, 10, 11, 12). intercom_8 has never logged to
Elasticsearch, and intercom_2 is a v1 spare, offline. The bench took it over the air too.

**Paused by the operator (2026-11-29 ~17:45 UTC), taken up again on 2026-12-04 for the start
of a call (W12).** ICOM-7 tracks it.

**Handover.** For a new session, the state in one place:
- **The start of a call is fixed and released (W12).** The thump (the mic woke up at every
  call: `de688b5`), the stale 38 ms opening (the AFE's delay: `dbfe9e6`), the button's click
  (`ad9f542`, `00dcba3`, `cc6b389`, `dc75e9b`) and the previous call's end carried into the
  next (`917632c`).
- **Pushed:** everything of W12 through `a7c8464`. This line's update is on the topic branch
  `pilot/intercom-voice-assistant/t16`, to go out with the next firmware push. esp-libs is even
  with `origin/main`.
- **The bench:** intercom_6 (v2) runs the release `a7c8464`, taken over the air; OTA is off for
  it in IoT Support again. In NVS: `microphone_gain_bits` 3, volume 0.8, `volume_scale_high` −14.6, and the
  notch off since Calibrate (next steps, item 3). It has the new partition table (W9).
- **Left open from the start of a call (W12):** the hang-up press clips the mic too (ICOM-9);
  intercom_9's idle tone; a 50 Hz hum during playback. The fresh canceller after a boot is
  ICOM-6 (W5).
- **The coredump partition over the air is parked** (operator, 2026-11-29): see W9.
- **Uncommitted:** nothing of this plan's, in either repo.
- **The notch shortcuts from the tuning call** (`~/bin/na`, `nb`, `noff`) are deleted: the test
  web's Calibrate tunes the notch per unit (next steps, item 3).
- **Found on the bench, not fixed (ICOM-8):** one failed DNS lookup at boot panics the
  intercom. At a restart during Calibrate, intercom_6 could not resolve `auth.ginbov.nl`, and
  esp-mdm's `ApplicationBase.cpp:81`, `ESP_ERROR_CHECK(load_device_configuration())`, aborted
  it (core dump, reboot). A boot should retry instead.
- **The environment holds the `iotsupport-agent` secret** (`295d26d`), for Enable OTA on the
  bench.
- **Next:** ICOM-9 (the hang-up click), then W5.2 or ICOM-6.
  The other open items are in ICOM-7.

Done and measured on the bench intercom (intercom_6, a spare production unit):

- The instrumentation (W1): a serial console, a working AFE dump, mic counters, runtime AFE
  control (`afe`), and the echo test in `tools/echo-test/` (its README says how to run it).
- The baseline (W2) and an A/B of 21 runs (W3). **FD with `nlp aggr` is the new default**
  (`1ed0f31`): the steady residual echo is 7–50 dB lower at the median.
- A memory leak in every state change, since June (`20d0072`).
- The event-loop stack (`e3ec780`), a recording's onset carrying the previous one's tail
  (`6d74613`), the old branch's L4, L5 and L8 (`13ccb48`), and mic settings applying without a
  reboot (`f642f3a`).
- The server-side items went to Pilot's `intercom-voice-assistant` project (W7).
- The volume series (W11.1, 2026-11-29, run twice): a loose PCB was much of the 250 Hz
  rattle. Glued, the late leaks fell 12–28 dB, and the canceller holds up to volume 0.9.
- The volume cap (W11.2): every intercom is on `volume_scale_high` −14.6 dB at volume 0.8,
  set by the operator; the firmware defaults match (`8ca0dda`).
- Real ChatGPT calls on the bench (2026-11-29), recorded beside the server with the harness's
  `listen` (`340f113`). **Double talk passed** by the operator's ear: FD with `aggr` does not
  chop the near end. **W4 is dropped**: bits 2 sent the operator's voice 10 dB quieter and
  left the loudest leaks as they were.
- **The case resonates at 225 Hz, and ChatGPT's voice sits on it** (W11.3). A playback notch
  in esp-audio-support, tried from the console, stops the mic clipping. It cuts the echo that
  holds the server's gate open from 7.5–7.8 s a minute to 0.5 s at −15 dB, Q 4, and to 1.2 s
  at −10 dB, Q 6. The operator heard the rattle go, and chose −10 dB at Q 6 by ear: −15 dB
  sounds thin.
- **The notch is in the firmware** (W11.3: esp-libs `2378e24`, Intercom `977d7bb`).
  - It is on by default at 223 Hz, −10 dB, Q 6.
  - Three optional `audio_config` fields set it, `playback_notch_hz`, `_db` and `_q`. A field
    a push leaves out keeps the unit's value, and a change applies without a restart.
  - Checked on the bench: the first boot on the old NVS takes the default and reaches
    `Startup complete`; changes apply live and survive a reset; a refused setting leaves the
    notch as it was.
- The coredump partition (W9, `aad9f1f`): in `partitions.csv` only. Each intercom gets it at
  its next USB flash; no flash round for it.
- **The start of a call** (W12, 2026-12-04, symptom 4). The thump was the mic waking up at
  every call; its clock now runs from boot (`de688b5`), and the stream's first 100 ms went from
  −10.1 dBFS to the room's noise. The 38 ms stale opening was the AFE's delay (`dbfe9e6`). The
  pop was the button's release, now blanked before the AFE (`ad9f542`, `00dcba3`, `cc6b389`,
  `dc75e9b`). The AFE carried the previous call's last frames into the next stream's first
  90 ms; it is flushed with silence after each call (`917632c`).

What the measurements left:

- **Symptom 1**, the first words after a boot: a fresh canceller leaks for about half a second,
  in every mode. In production that is the first call after an OTA install (W5.2).
- **Symptom 2's remainder** is the case's 225 Hz resonance, which no canceller removes: it
  rattles, and the rattle's distortion is not in the reference. The volume cap (W11.2) and the
  notch (W11.3) keep the drive under its onset. A chamber-like echo in the AFE output is left,
  probably reverb past the canceller's ~128 ms filter.
- **Symptom 3** is mostly the server's mic gate (W7); slice 006 lowers it to 500. At bits 3
  the operator's voice clears 500 in 72% of its frames.
- **Symptom 4's remainder** (W12): the hang-up press clips the mic at the call's end (ICOM-9).
  Found on the way and left: intercom_9's idle tone, and a 50 Hz hum during playback.

Next, in this order:

1. **Done:** the notch in the firmware (W11.3).
2. **Done:** W10, the release (2026-11-29).
3. **Done (2026-11-29), unpushed in IntercomServer:** the test web (IntercomTestWeb) has the
   notch fields in its Audio Configuration dialog, and a **Calibrate** button beside them.
   - **The measurement.** Calibrate switches the intercom's processing off (the AFE, both auto
     volumes and the notch), at volume 0.8, which costs two restarts. It plays three
     exponential sweeps, 80–2000 Hz at −30 dBFS, and records the raw mic. It finds the peak in
     150–350 Hz by Farina deconvolution, then restores the intercom exactly.
   - **The proposal.** It fits the firmware's own peaking filter to the peak: frequency, gain
     and Q. The gain is capped at −10 dB, and a capped notch is centred on the detected peak.
     A peak under 6 dB of prominence gives "off" (0 dB).
   - **OK and Cancel.** The popup plots the response, with and without the proposed notch. OK
     saves all three fields; Cancel saves nothing.
   - **The fleet, calibrated by the operator (2026-11-29, 19:05–19:15 UTC).** Of the eight
     intercoms online, one keeps a notch: Woonkamer (intercom_10), at 243 Hz, −6.3 dB, Q 6.6.
     Its peak was +5.4 dB at 245 Hz, and with the notch it measures −0.8 dB. The other seven are
     off, saved as 223 Hz, 0 dB, Q 6.
   - **intercom_6, the bench unit, is off too.** Before, it showed +14.5 dB at 227 Hz and was
     proposed 227 Hz, −10 dB, Q 7.6. Then the operator glued loose wires inside it, and the
     227 Hz peak was gone. Pushing its back shut by hand brings a peak of +14 to +17 dB at
     about 360 Hz, with a deep dip after it; with the back as it sits, it is flat. 360 Hz lies
     outside the 150–350 Hz search window, and the operator ruled the window stays as it is.

   - **Parked (operator, 2026-11-29):** a louder sweep that finds where a unit starts to rattle.
4. ICOM-9, the hang-up press's click (W12). The console's `button` (`288afae`) lets the bench
   test it without a finger.
5. W5.2 (ducking while the canceller is fresh), with the harness's `--fresh`, or ICOM-6.
6. Later: the chamber echo (W11.3, item 3), and a crash on the bench, to show a core dump fits
   64 KB and uploads (W9).

## Symptoms

1. The first word or few words of far-end audio come back as echo; after that it is acceptable.
2. A soft residual echo is always there.
3. ChatGPT has trouble hearing the operator.
4. Every call opens with a thump, and a pop follows within its first second (ICOM-7; W12).

## Causes, most likely first

The reference-timing design checked out: the AEC reference is timestamped per DMA block and lined
up against the recording clock, the bulk delay is ~0–3 ms, and no DMA underrun or AFE ring-buffer
overflow shows in the logs. What remains is configuration.

- **C1 (symptom 3): IntercomServer's mic gate.** The server forwards mic audio to ChatGPT only
  after the per-packet RMS has stayed above 1500 (−27 dBFS) for 60 ms, and closes again on every
  speech-stopped (`IntercomServer/ChatGpt/ChatGptConfiguration.cs:77-84`,
  `Conversation.cs:689-790`). Production logs show it opening at RMS 1527–4858: speech sits 0–10 dB
  above the cutoff, so soft speech and word onsets are lost. Also, the conversation starts
  1.2–1.9 s after the device starts recording, and words in that window are dropped.
  OpenAI's `input_audio_noise_reduction` is off and no input transcription is configured.
- **C2 (symptoms 2, 1): weak residual-echo suppression, then AGC gain on the residual.**
  `I2SRecordingDevice.cpp:94,101` runs `AFE_TYPE_VC` with `AEC_MODE_VOIP_HIGH_PERF`. Espressif's
  esp-sr docs describe VOIP mode as no longer supported and FD as recommended, and say the NLP
  (residual-echo suppression) level only takes effect in FD mode, so `aec_nlp_level` is ignored
  today. The WebRTC AGC comes last with +9 dB compression gain and a −3 dBFS target
  (`:150-156`): while the operator is silent it lifts the residual echo by up to 9 dB.
- **C3 (symptom 1): the canceller starts unconverged after every boot.** The AFE is created once
  and never reset, so it keeps its filter between calls within a boot. But every `audio_config`
  change reboots the device (`Device.cpp:212-219`), and devices reboot often (123 AFE creations in
  30 days of logs). If the echo is only bad on the first call after a boot, this is it; if every
  response onset leaks, it is the canceller re-adapting after silence, which C2's suppressor also
  covers.
- **C4 (symptoms 2, 3): the mic may clip before the canceller.** `microphone_gain_bits` 3 plus the
  int16 clamp (`I2SRecordingDevice.cpp:357-359`) clips anything above −18 dBFS of the INMP441's full
  scale (~102 dB SPL). The echo inside the box, a few cm from the speaker, can reach that. Clipped
  echo is nonlinear and the linear filter cannot cancel it. Unmeasured.
- **C5 (symptom 2): the echo tail may outlast the filter.** `aec_filter_length` 4 is ~64 ms in
  VOIP mode (16 ms frames). FD mode uses 32 ms frames, so the same 4 may already cover ~128 ms.
- **C6: an uncounted mic RX DMA overflow** would shift the mic against the reference until the
  next `start()`. No overflow callback is registered, so it would go unnoticed. Low likelihood.
- **C7 (symptom 3): NS and AGC compression** can hurt speech recognition (esp-sr warns about NS).
  Low–medium; OpenAI's own noise reduction is the alternative.

Ruled out or not needed: a reference-timing bug, an esp-sr upgrade (nothing relevant since FD
arrived in 2.4.3), and the old review's Q1 as proposed (gain bits 3→1 would make the stream 12 dB
quieter after the AGC and push speech further under C1's gate).

## Work items

State: `todo`, `doing`, `done`, `needs operator`.

### W1 Instrumentation — done (2026-11-28)

- **W1a Serial debug console — done (`1b9c8da`).** USB-Serial-JTAG is now the primary console
  (UART0 no longer prints; nothing on the board uses it). `heap`, `tasks` (stack high-water and
  CPU), `state`, `audio [<name> <value>]` (same path as MQTT `audio_config`: writes NVS and
  reboots), `log`, `restart`. Its task: 4096 bytes, core 0, priority 1.
- **W1b–c — done (`4132c35`).** **W1d — done (`9ac0093`).** **W1e — done** (`451bcc4`,
  `52f3155`). Notes from building them:
  - The dump has its own socket and a 32 KB PSRAM ring drained by its own task, so a slow send
    never delays the feed or fetch tasks (2.3% CPU; `read_task` stays at ~72%).
  - `afe` recreates the AFE in 36–90 ms while recording, without RX overflows or a heap change.
    FD's own defaults turn NS and AGC off and pick another AGC; the console forces WebRTC NS/AGC
    in both types so the two compare like for like.
  - **The fetch task now fetches only what has been fed.** This changes the production fetch
    path (same mic latency; the "Ringbuffer of AFE is empty" warning at a recording's end is
    gone), so it is in the bench OTA check's scope.
  - The endpoint list has a lock now, since the console can change it while the fetch task
    sends to it.
  - Memory and CPU while recording:

    | | internal free | PSRAM free | `read_task` (core 1) |
    |---|---|---|---|
    | VC, filter 4 | 29 K | 279 K | 71% |
    | FD, filter 4 | 91 K | 211 K | 70% |
    | FD, filter 8 | 83 K | 101 K | 102% — does not keep up |

    esp-sr panics when a create runs out of memory (FD with filter 16 rebooted the bench), so
    `filter` is capped at 8. In VC, `filter 8` changed neither memory nor CPU: VOIP mode may
    ignore it.
- **W1b AFE dump that works (L3).** Gated at runtime: off at boot, started with `dump <host:port>`
  on the console. Sends the AFE input (mic and reference, interleaved) and the AFE output, each
  with a frame index, in datagrams that fit 1472 bytes (format "ICD1", in the harness README).
- **W1c Counters**: mic samples clamped per second (C4) and mic RX DMA overflows (C6), in
  `audio_stats`.
- **W1d Console control for the test**: register/remove a mic endpoint, recording on/off, dump
  target, and the AFE settings C2–C5 need (mode, NLP level, filter length, AGC gain, NS/AGC on/off)
  applied by recreating the AFE, so one flash covers every A/B.
- **W1e Echo test harness** in `tools/echo-test/`: plays a far-end signal (speech plus a sweep) to
  the bench intercom's UDP 11106, records its mic stream and the dump on the environment's
  published UDP ports 5101/5102 (`.kubecoder/config.yaml`; the intercom reaches the pod only on
  `<env-id>.home`), and reports: reference→mic delay, echo coupling, clipping, residual echo
  level over the first 2 s and afterwards, and ERLE.

### W2 Baseline — done for the defaults (2026-11-28)

Today's settings (VC/VOIP, filter 4, NS on, AGC +9 dB, `microphone_gain_bits` 3), the bench
intercom at its configured volume, `tools/echo-test` (`451bcc4`, `52f3155`). Runs in
`/work/scratch/echo-runs/20261128T201925Z-baseline` (first speech after a boot) and
`…T202249Z-baseline-repeat` (3 minutes later):

| | after boot | 3 min later |
|---|---|---|
| reference→mic delay | 2.6 ms | 2.6 ms |
| echo at the mic vs the reference | +17.8 dB | +17.9 dB |
| speech A 0–0.5 s: residual, ERLE | −40 dBFS, 18 dB | −63 dBFS, 41 dB |
| speech A 0.5–2 s | −59 dBFS, 37 dB | −60 dBFS, 38 dB |
| speech A 2 s–end (mean) | −34 dBFS, 10 dB | −33 dBFS, 9 dB |
| sweep: residual, ERLE | −24 dBFS, 5 dB | −23 dBFS, 5 dB |
| AFE output in silence, before / after speech | −78 / −58 dBFS | −77 / −58 dBFS |

What it shows:

- **C3 is real**: the first half second after a boot leaks 23 dB more than the same signal three
  minutes later. Whether it also comes back after a long idle is still to measure.
- **The echo is 18 dB louder at the mic than the reference** (26 dB around 250 Hz, where the
  canceller removes nothing), and after the first 2 s the residual is dominated by 100 ms bursts at
  −13 to −15 dBFS while its median is −64 to −69 dBFS. The mic reaches full scale from volume 0.6.
  Too much pre-AFE gain (C4) now looks like a main cause of symptom 2, beside C2: lowering
  `microphone_gain_bits` moves up in W3.
- **The floor in silence rises 20 dB after speech** (−78 → −58 dBFS): the AGC or comfort noise
  (C2).
- Echo energy past 64 ms is −26 dB, past 128 ms −37 dB: the filter length (C5) is a minor term.
- No gaps, underruns, RX overflows or dump losses; the AFE output trails its input by 128 ms.

### W3 Echo canceller configuration (C2, C3, C5) — done (`1ed0f31`)

**Decided by the measurements: FD, `nlp aggr`, `filter 4` become the firmware defaults.** Not
`veryaggr` (no consistent gain over `aggr`, more risk of chopping in double talk), and not a
longer filter (FD with filter 8 takes 102% of core 1; the echo past 128 ms is −37 dB anyway).
Done: `1ed0f31` builds boot and the `afe` console from the same settings (FD, aggr, filter 4,
WebRTC NS, WebRTC AGC 9 dB / 3 dBFS, linear gain 1), and the bench boots into
`AEC(FD_HIGH_PERF, NLP_AGGRESSIVE) -> NS(WebRTC) -> AGC(WebRTC)`. Internal RAM free went from
~29 K to ~108 K, since FD keeps its buffers in PSRAM (211 K PSRAM free).

The A/B, 2026-11-28 20:48–21:17 UTC, 21 runs in `/work/scratch/echo-runs/20261128T2048*` to
`T2116*`, harness `53a2a75` (`--afe`, `--fresh`). Each cell fresh/settled: "fresh" right after
the AFE is recreated, "settled" the run after. AFE output in dBFS; repeated runs agree within
±1 dB; −130 is the NLP's digital silence. b = `microphone_gain_bits`.

| | VC b3 (today) | VC b2 | VC b1 | FD b3 | FD b2 | FD b2 veryaggr | FD b2 AGC 3 | FD b2 AGC off | FD b2 AGC 3, vol 0.8 |
|---|---|---|---|---|---|---|---|---|---|
| speech A 0–0.5 s, mean | −34/−60 | −45/−74 | −51/−79 | −32/−57 | −38/−70 | −40/−79 | −40/−77 | −46/−79 | −38/−45 |
| speech A 0.5–2 s, median | −67/−67 | −70/−73 | −76/−76 | −85/−72 | −85/−130 | −84/−130 | −130/−130 | −80/−130 | −65/−72 |
| speech B 2 s–end, median | −64/−65 | −70/−72 | −78/−79 | −69/−68 | −83/−79 | −77/−72 | −93/−92 | −87/−80 | −79/−84 |
| 2 s–end, loudest 100 ms | −14 | −18 | −24 | −14 | −17 | −17 | −22 | −26 | −18 |
| ERLE at 250 Hz (dB) | 0 | −4 | −5 | 1 | −4 | −4 | 0 | 3 | 0 |
| floor after speech | −58 | −65 | −72 | −57 | −63 | −62 | −68 | −70 | −69 |
| clipped mic samples | 3 | 0 | 0 | 3/2 | 0 | 0 | 0 | 0 | 0 |

What it shows:

- **FD with `aggr` cuts the steady residual (symptom 2) by 7–50 dB at the median**, at the same
  gains, and the AFE's own latency drops from 96 ms to 38 ms.
- **The loudest leaks are a nonlinearity at ~250 Hz** that no setting cancels: there the mic's
  2nd harmonic is as loud as the fundamental, elsewhere 35–44 dB below. A rattle or the speaker
  at its limit. This is the remaining "soft echo" once FD is in: see W11.
- **Volume 0.8 breaks the cancelling**: +4.4 dB of volume, +46 dB of residual, harmonics up
  6–9 dB. Nonlinearity again: W11.
- **The start-of-call leak (symptom 1) is a fresh canceller**, −32 to −51 dBFS in the first
  half second in every configuration, FD included. After 10 minutes idle it did not come back
  (−72 against −78 settled). See W5.
- **AGC 9 → 3** lowers the leaks and the floor by 5–6 dB, but only by giving everything less
  gain, near-end speech included: not decided (W4).
- The floor rising after speech is not the AGC (it stays with the AGC off). Unexplained, minor.

Not settled by any of this (no near-end talker on the bench): double-talk chopping with `aggr`,
the near-end level against the server's mic gate, what NS does to recognition, and whether other
intercoms have the 250 Hz rattle.

### W4 Microphone gain and AGC (C4) — dropped (2026-11-29)

**Dropped: the fleet keeps `microphone_gain_bits` 3.** Two ChatGPT calls on the bench, 12:25
and 12:34 UTC (`/work/scratch/echo-runs/20261129T122534Z-call1-bits3` and
`…T123401Z-call2-bits2`), FD, `aggr`, volume 0.8, the server's gate presumed at 500:

| | bits 3 | bits 2 |
|---|---|---|
| near end alone, out (RMS) | −27.5 dBFS (1384) | 10 dB lower |
| its frames above the 500 gate | 72% | 40% (8 of 19 utterances never open it) |
| far end only, out, median | | 10 dB lower |
| loudest leak | −15 dBFS | −15 dBFS |
| clipped mic samples, echo only | 38 | 0 |

Bits 2 buys headroom and nothing against the leaks, which are the case's rattle (W11.3), and
it costs the voice the gate needs. With the notch, bits 3 did not clip at all (W11.3). AGC
stays at 9 dB. What follows is the original item.

`microphone_gain_bits` 3 → 2: no clipping at the bench's volume (3 samples → 0) and the echo at
the mic from +18 to +12 dB over the reference; on a like-for-like scale the canceller does
neither better nor worse, so this buys headroom. Bits 1 buys nothing more. With the
`min(bits, 16)` clamp from the old branch.

It lowers the near-end voice as well: the AFE output fell 2 dB with bits 2, and bits 2 with
AGC 3 sends the voice up to 12 dB quieter than today. With the server's gate at 1500 that makes
symptom 3 worse, so W7.1 (or GPT-Live's removal of the gate) lands first, and the operator
checks the level by voice. AGC 9 → 3 only after that check. Deployed intercoms keep their NVS
value, so the change is an `audio_config` push to each, or a one-time migration. Since
`f642f3a`, a push that changes only `microphone_gain_bits` applies at once, without a reboot.

### W5 Start of call (C3) — todo

Measured: only a freshly created canceller leaks; idle time does not undo it. In production the
AFE is created at boot, and intercoms boot on OTA installs and the rare fleet-wide panic (W9),
so it is the first call after a release. Not the thump and the pop that open every call: those
are the mic's and the button's (W12). Two parts:

1. Apply `audio_config` without a reboot, so a settings change does not reset the canceller.
   **Partly done (`f642f3a`):** `microphone_gain_bits`, `recording_auto_volume_enabled` and
   `recording_smoothing_factor` apply at once (and are still saved), and an `audio_config`
   that changes nothing no longer reboots. The rest still save and restart: making them live
   needs esp-audio-support's `AudioPlayer` to take a new volume range (`volume_scale_low`,
   `volume_scale_high`), a new auto-volume setting (`playback_auto_volume_enabled`,
   `playback_target_db`) and a new ring and lead (`audio_buffer_ms`, which also resizes the
   recorder's reference buffer); `enable_audio_processing` changes what feeds the AFE and stays
   on restart. That is a change in esp-libs, from its own environment.
2. **Todo.** For the first call after a boot: while the canceller is fresh, duck the AFE output during
   far-end activity (half duplex) for its first few seconds of far-end audio. Needs a bench A/B
   with the harness's `--fresh`, and the operator's ear for the near-end cost.
3. **Parked as ICOM-6** (operator, 2026-11-29: not important enough now). The alternative to
   ducking: train the canceller silently at boot by feeding the AFE noise run through a stored
   speaker-to-mic impulse response. esp-sr's AEC has no way to save or load its state.

### W6 Mic RX overflow (C6) — done in W12 (`de688b5`)

Re-anchor `recording_time` when an overflow fires. Since `de688b5` the reference lines up
against a time base counted in mic frames, each overflow's dropped DMA buffer counted in.

### W7 IntercomServer, ChatGPT input (C1, C7) — needs operator

Handed to Pilot's project `intercom-voice-assistant` (the move to GPT-Live-1.1, IntercomServer
slice 006) on 2026-11-28: Pilot added this list and a copy of this plan to the slice's record and
restarted its planning on it. Its outcome, and the before/after debug captures it asks pvginkel
for, are read there with the `pilot-projects` tools; Pilot does not write into this environment.
A change to this plan that matters to the server side is sent to Pilot in a conversation about
that project.

What slice 006 plans (Pilot, 2026-11-28 21:39 UTC): the mic gate stays, reshaped for GPT-Live
(it sends silence while closed and closes after a quiet spell) with its threshold down from 1500
to 500; whether it can go is judged at the project's voice check (t4, plan note n9), with a first
call after an OTA install among the test conversations. So W4 can go ahead once slice 006 is
deployed with that threshold, on pvginkel's go. Tonight's results went to Pilot too (note n9).

In IntercomServer and IntercomDeploy; production config, so the operator rules on each:

1. `CHATGPT_MIC_GATE_THRESHOLD` 1500 → ~500 (−36 dBFS) now; consider 0 once W3 has the echo
   down, since the gate exists mostly to keep echo out.
2. Buffer the mic from the device's recording start until the conversation is up, so the first
   words are not lost.
3. Turn on input transcription, to see what ChatGPT heard; and try
   `input_audio_noise_reduction: near_field`.
4. Diagnose with `CHATGPT_DEBUG_AUDIO_DIR` (mic, model-input, sent and received WAVs per
   conversation) and `scripts/mic_gate_sim.py`.
5. Minor: `OnAudioReceived` is an `async void` per packet and ignores the counter, so packets can
   reorder.

### W8 Hygiene from the old branch — done but for the DMA size

Done in `13ccb48`: L4 (`start()`'s result), L5 (AEC on, SE and WakeNet off are set, not
asserted), L8 (the README points at `board_config.h`), and the `min(bits, 16)` clamp; L3 is
W1b. findings.md marks them closed.

Left: `PLAYBACK_DMA_MS` 90 → 60 (`7de9c26`'s figure, not 30), checked against
`audio_stats.output_underruns` on a stream, since an underrun shifts the reference for the
rest of it. It plays audio, so it waits for an audio session. After it,
`origin/proposed-audio-improvements` holds nothing more to take and can be deleted.

### W9 Hygiene found on the way — partly done

- **Done (`20d0072`): a memory leak in every state change.** `Application::state_changed()`
  never freed the state JSON, which `send_state()` only borrows: ~2.3 KB of internal RAM per
  recording on/off, volume or playing change, since the MDM migration (`1f3d444`, 2026-06-02).
  About 20 changes exhausted internal RAM on the bench; after the fix, 20 changes leave it
  unchanged. Production shows no reboots from it: IoT Support's forwarded device logs
  (Elasticsearch `logstash-http-*`, field `entity_id`) for 15–28 Nov show the six production
  intercoms up for days at a time, rebooting together on OTA installs (a burst on 27–28 Nov) and
  in two fleet-wide PANICs (15 Nov 00:16, 22 Nov 04:33, the same second on every device), and no
  out-of-memory line. So in daily use C3 hits the first call after an OTA install, which on
  2026-11-28, a day of several releases, was often.
- The two fleet-wide PANICs have an unknown cause: the panic output is not forwarded, only the
  next boot's `ESP_RST_PANIC`. A common trigger (Wi-Fi, the broker) is likely. **The core dump
  is already half there:** `CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH` is on, and esp-mdm's
  `ApplicationBase` (esp-libs) checks for a dump to upload at every boot. But `partitions.csv`
  has no `coredump` partition, so nothing is ever saved. intercom_3 in its #94 reset loop on the bench
  (2026-11-29) logged `No core dump partition found!` and `Core dump write failed`.
  **Done (`aad9f1f`, operator's ruling 2026-11-29): `partitions.csv` has a 64 KB `coredump`
  partition** in the free space after `ota_1` (0x3F0000–0x400000 of the 4 MB flash); nothing
  else moves, so NVS survives. It goes out with W10. An OTA install writes an app slot only,
  never the partition table, so each intercom gets the partition at its next USB flash. A way
  to add it over the air is written up in
  [coredump-partition-ota-plan](coredump-partition-ota-plan.md), and **parked** (operator,
  2026-11-29: not now). The release ZIP carries `partition-table.bin` (IoT Support's `upload.sh` packs every file
  `flasher_args.json` lists), so a USB flash from IoT Support writes the new table. On the old
  table the firmware logs `No core dump partition found!` as before. On the new one, esp-mdm's
  `CoreDumpUploader` finds a blank partition and logs `No core dump found to upload`. Not yet
  checked on hardware: that a panic's dump fits 64 KB (ELF, every task) and uploads at the next
  boot.
- **Done (`6d74613`): a recording started with the previous one's tail**, 16–48 ms the AFE
  still held, the kind of onset artefact the voice-assistant project suspects. A recording now
  discards the AFE output of frames fed before it started; the canceller is not reset. Whether
  the AFE's own ~38 ms delay still lets some of the tail through shows in the dump on the next
  audio session. It did, the last 38 ms; `dbfe9e6` drops them (W12).
- **Done (`e3ec780`): `sys_evt` had 288 of 2304 bytes of stack left**; it has 1660 of 3584 now.
  The main task had 1972 of 6144 left with OTA off; the update check runs on it, so the bench
  OTA check measures it with OTA on.
- A restart runs the shutdown handlers twice (the MQTT disconnect during shutdown makes esp-mdm
  call `esp_restart()` again). Harmless so far.
- The local `sdkconfig` is untracked and never regenerated by the build; this environment's was
  stale (power management on, UDP mailbox 6). It was deleted and regenerated on 2026-11-28. CI
  starts clean, so releases were not affected. Delete `sdkconfig` after changing
  `sdkconfig.defaults` or an esp-libs component's defaults.
- Optional: ESP-IDF may be upgraded (operator, 2026-11-28). Nothing in this plan needs it; esp-sr
  is a separate component. If done, it changes the Jenkinsfile pin and the environment's
  `esp-idf` catalog tool together.

### W10 Release — done (2026-11-29)

The release is everything on local `main` after `43deb39`. Before the push:

1. **Done (2026-11-29):** the operator's ear on a ChatGPT call. FD with `aggr` does not chop
   the near end in double talk.
2. **Done (2026-11-29): the build and the gates at HEAD.** v1 and v2 build, esp-audio-support's
   59 host tests pass, and lint is clean (arch-validate, clang-format).
3. **Done (2026-11-29, 17:08–17:12 UTC): the bench OTA check (CLAUDE.md).**
   - The candidate was a clean v2 build of `82fc8fe`, in `/work/scratch/candidate/v2`, made as CI
     makes it, from `sdkconfig.defaults` with no local `sdkconfig`. Its `sdkconfig` matched the
     local one line for line.
   - OTA on for intercom_6, through the `kubecoder:iotsupport` skill with the operator's leave.
     The candidate's check logged `New firmware version: 43deb39, current 82fc8fe` and
     downloaded and installed it in 29 s. `43deb39` logged `Firmware already up to date.` and
     reached `Startup complete`. So the candidate can fetch a fix.
   - **`main`'s stack with OTA on: 1348 of 6144 bytes left at its deepest**, read with `tasks`
     during the download, twice. That is after the TLS handshake, since the check and the
     download are one HTTPS request. With OTA off it is 2052. The image check after the
     download was not measured: the unit restarts straight after it.
   - **More margin, afterwards (operator, 2026-11-29): the main task's stack is 8192 bytes**
     (`5548068`, not yet pushed). In a second bench OTA check it had 3396 bytes left during
     the download, and 4020 with OTA off. Internal RAM stays at 104 K free, 94.5 K at its
     least. That candidate also installed `676abb5` over the air and reached `Startup
     complete`.
   - OTA off again, and the candidate flashed back. The notch's NVS settings survived, and the
     boot shows the `coredump` partition.
4. **Done without new hardware work:**
   - FD's 32 ms reads from boot on a real stream. Every `audio_stats` line from the bench's A/B
     and the four calls (109) has 0 `output_underruns` and 0 `mic_rx_overflows`. The stream's
     own `underruns` (1–5 in a call) count the server's packets running dry within the grace,
     not the DMA.
   - The console's primary USB-Serial-JTAG with no host, by IDF 5.5.3's source. The VFS write
     returns at once when `usb_serial_jtag_is_connected()` is false, which it is a few ticks
     after the host's last SOF. With a host that does not read, the driver waits at most 50 ms
     once, then drops output without waiting until the port drains. Never tested on a charger.
   - The v1 build stays untested on hardware: it differs from v2 in Wi-Fi TX power only. The
     v1 intercoms (intercom_1 and intercom_2) are spares and none is online (operator,
     2026-11-29), so the release reaches no v1 unit.
5. **Done (2026-11-29): the push**, on the operator's go. esp-libs went first
   (`d1a9c19..2378e24`), then Intercom (`43deb39..676abb5`). Firmware/Intercom #97 built and
   uploaded both versions in 3m22s, by 17:16 UTC. The eight intercoms with OTA on (3, 4, 5, 7,
   9, 10, 11 and 12) installed it at once. In Elasticsearch, each logged `New firmware
   version: 676abb5, current 676abb5` and `Startup complete` by 17:17, with the pipeline
   `AEC(FD_HIGH_PERF, NLP_AGGRESSIVE)`, the notch at 223 Hz, −10 dB, Q 6, and no error lines.
   The only warnings were esp-sr's two about NS and WakeNet, which the bench logs too.

### W11 Playback nonlinearity (symptom 2's remainder) — done: a loose PCB glued, the volume capped

The loudest residual left with FD is the ~250 Hz nonlinearity, and volume 0.8 makes it far
worse. The operator heard it during the A/B as a resonance at the start of the sweep (its
100–300 Hz part) and somewhere in the second speech passage, so it is acoustic, not an
artefact of the measurement. The speaker is a Visaton FR 7 in the operator's own 3D-printed
case, padded, not tuned.

**Ruling (operator, 2026-11-28): cap the volume** rather than work on the case or filter the
playback; the A/B's level was louder than an intercom needs. The A/B ran at the bench's volume
0.6 with `volume_scale_low` −30 and `volume_scale_high` −8 dB, which is −16.8 dB, and FD
cancelled well there; 0.8 (−12.4 dB) broke it.

1. **Done (2026-11-29), twice. Much of the 250 Hz "resonance" was a loose PCB in the case.**
   It had come loose earlier, and the operator glued it back between the two series (11:52–11:56,
   board unplugged). FD, `aggr`, filter 4, AGC 9 dB, `microphone_gain_bits` 2 (W4's value, so
   mic clipping doesn't blur the speaker's knee), settled canceller, in
   `/work/scratch/echo-runs/20261129T1[12]*-knee*`. Series 1 (loose PCB) ran 11:39–11:46 UTC;
   its 0.6 is the repeat, since the first 0.6 run came right after a boot and caught a sound in
   the room. Series 2 (glued) ran 11:57–12:04, after a warm-up run. AFE output in dBFS, series
   1 / series 2:

   | volume (playback gain, dB) | 0.4 (−21.2) | 0.5 (−19.0) | 0.6 (−16.8) | 0.7 (−14.6) |
   |---|---|---|---|---|
   | coupling at 250 Hz (dB) | 18.8 / 16.7 | 18.9 / 16.0 | 18.7 / 15.3 | 18.3 / 15.3 |
   | speech A 0.5–2 s, loudest 100 ms | −59 / −64 | −58 / −64 | −53 / −45 | −35 / −63 |
   | ERLE speech A 0.5–2 s (dB) | 36 / 39 | 39 / 41 | 36 / 28 | 20 / 43 |
   | speech A 2 s–end, loudest 100 ms | −34 / −62 | −28 / −62 | −23 / −43 | −19 / −31 |
   | speech B 2 s–end, loudest 100 ms | −28 / −56 | −23 / −50 | −19 / −49 | −16 / −35 |
   | sweep, 250 Hz band | −21 / −27 | −17 / −24 | −15 / −22 | −13 / −18 |
   | ERLE at 250 Hz (dB) | −2 / 2 | −3 / 1 | −3 / 0 | −3 / −1 |

   Series 2 above 0.7:

   | volume (playback gain, dB) | 0.8 (−12.4) | 0.9 (−10.2) | 1.0 (−8.0) |
   |---|---|---|---|
   | ERLE speech A 0.5–2 s (dB) | 35 | 36 | 27 |
   | speech A 2 s–end, loudest 100 ms | −26 | −22 | −21 |
   | speech B 2 s–end, loudest 100 ms | −29 | −26 | −23 |
   | sweep, 250 Hz band | −17 | −16 | −15 |
   | mic peak; clipped samples | −3; 0 | −1; 0 | 0; 22 |

   - **Glued, the late leaks are 12–28 dB lower at every volume.** The coupling at 250 Hz is
     2–3.4 dB lower, and 1.2 dB lower overall. The late-leak level of series 1's 0.4 (−28 to
     −34 dBFS) is reached only at 0.7–0.8 now.
   - Glued, the canceller holds up to 0.9 (ERLE ≥ 35 dB after the first half second). The late
     leaks stay flat up to 0.5 (−62 dBFS in speech A), jump ~19 dB at 0.6, then climb more
     slowly to −21 at 1.0. The always-present residual (the median frame) stays at −67 to −71
     dBFS at every volume: these are bursts.
   - Some nonlinearity remains (the canceller still removes nothing at 250 Hz, and the leaks
     still jump between 0.5 and 0.6), so another loose part or the speaker itself is possible.
   - **The 0.7 knee in the first 2 s did not reproduce:** in series 2, 0.7 holds (ERLE 43 dB)
     and 0.6 leaks. Those early windows vary more from run to run than the A/B's ±1 dB, so the
     late leaks are the measure to go by.
   - With bits 2 the mic clips only at 1.0. At the fleet's bits 3 (6 dB more), the mic peak
     reaches full scale from ~0.7. Neither series compares dB for dB with the A/B, whose
     coupling at 250 Hz was 20.5 dB.
   - Other intercoms are in the same case, so a loose PCB in any of them would rattle the
     same way.
2. **Done (2026-11-29): the cap is today's 0.7, `volume_scale_high` −8 → −14.6 dB (operator's
   ruling).** I had recommended −19 dB, the loudest volume before the glued unit's late leaks
   jump. The operator pushed the new `audio_config` to every intercom, intercom_6 included
   (12:14 UTC on the bench: a reboot, then `Volume scale high: -14.6`), and set every
   intercom's volume to 0.8 in Home Assistant, which is −17.7 dB: 0.9 dB under the old 0.6.
   `8ca0dda` makes the same values the firmware defaults (volume 0.8, −14.6 dB), for a unit
   whose NVS is empty. Every deployed unit has both in NVS, since each save writes the whole
   configuration.
   - At the fleet's `microphone_gain_bits` 3, the mic peak at 0.8 is ~−2 dBFS, and it reaches
     full scale toward 1.0 (−14.6 dB is where the glued unit peaked at −5 dBFS with bits 2).
     W4's bits 2 gives it 6 dB of headroom.
3. **Not needed:** the operator set the volumes and the cap on every intercom themselves.

### W11.3 The case's 225 Hz resonance, and a playback notch — doing

**On a real call the cap was not enough.** In the first ChatGPT call (W4's table) the operator
heard her voice rattle, and she paused as if she heard it too. In the recording's right
channel, what went to the server, every word of hers carried an electrical-sounding buzz.

**The cause: a resonance at 225 ± 1 Hz, and ChatGPT's voice sits on it.** A subagent's sweep
analysis of the W11.1 runs and the calls (scripts in `/work/scratch/resonance/`) found:
- one resonance on intercom_6 at 225 Hz. At volume 0.4 its response is down 3 dB at 216 and
  230 Hz, and down 10 dB at 198 and 237 Hz;
- the rattle starts once the server sends about −25 dBFS of 225 Hz content (sine RMS), and
  keeps going down to about −31: it has hysteresis;
- her 212–243 Hz band runs −22.5 dBFS at p90 and −17.1 at p99, so her F0 drives it past the
  onset;
- the rattle's distortion is broadband (350 Hz–8 kHz) and not in the reference, so no
  canceller removes it. The canceller's timing is fine: the echo delay stays at 2.1 ms through
  the calls, as on the test signal;
- the speaker's other peaks (416, 1844, 3012 and 4206 Hz) do not distort;
- before the PCB was glued the resonance sat nearer 250 Hz, so other units may be 10–25 Hz away.

Compressing at the server (the operator's question) would not fix it: the problem is the
energy at one frequency, and a compressor lowers everything. A narrow cut there does.

**The notch, on the bench (uncommitted).**
- esp-audio-support has a new `PeakingFilter`, an RBJ peaking biquad (6 host tests).
- `AudioPlayer` runs it after the tone mix and before the gain. That is ahead of the I2S tap,
  so the canceller's reference carries the notch too.
- The firmware's console has `notch [<Hz> <dB> [<Q>]|off]`, until the next boot.

Call 3, 13:20 UTC (`…T132042Z-call3-notch-toggle`, 172.8 s), bits 3, the notch at 223 Hz,
−15 dB, Q 4, switched on and off every 15 s by `listen --toggle-notch`:

| | notch off | notch on |
|---|---|---|
| reference, 212–243 Hz against 400–1000 Hz | −3.6 dB | −13.2 dB |
| reference level | −43.9 dBFS | −46.1 dBFS |
| far end only, out: median / p90 | −56.4 / −32.4 dBFS | −64.3 / −50.2 dBFS |
| loudest 100 ms | −14.2 dBFS | −22.2 dBFS |
| ERLE | 23.9 dB | 31.8 dB |
| echo holding the gate open, at 500 / 1500 | 7.8 / 2.9 s a minute | 0.5 / 0.1 s a minute |
| clipped mic samples | 151 | 0 |

All five on/off pairs agree. With the notch on, the p90 runs −46 to −57 dBFS and the maximum
−34 to −44; with it off, −29 to −40 and about −14. In the earlier smoke test without a notch,
the spread between a run's halves was 1–4 dB. The operator heard the rattle come and go, and
she sounds thinner with the notch on.

Call 4, 13:42 UTC, the tuning (`…T134145Z-call4-notch-tune`, 155.6 s): the operator switched
between −15 dB at Q 4 and −10 dB at Q 6 by hand, with the `na` and `nb` shortcuts, which run
`echo_test.py notch`. `listen` reads the notch's changes from the device log. **Ruling by ear:
−10 dB at Q 6 is clearly better**, and they kept it for the rest of the call. In the table,
−15 dB has only 12 s, the first two switches 6–12 s apart:

| | off | −15 dB, Q 4 | −10 dB, Q 6 |
|---|---|---|---|
| seconds (far end only) | 38.1 (20.2) | 11.6 (8.3) | 102.4 (69.1) |
| reference, 212–243 Hz against 400–1000 Hz | −4.7 dB | −16.8 dB | −12.0 dB |
| far end only, out: median / p90 | −55.6 / −32.4 dBFS | −64.9 / −51.7 dBFS | −59.9 / −42.7 dBFS |
| loudest 100 ms | −12.2 dBFS | −43.6 dBFS | −17.8 dBFS |
| far-end-only frames above −30 dBFS | 7.2% | 0 | 0.5% (16 of 3456) |
| ERLE | 21.9 dB | 32.2 dB | 28.8 dB |
| echo holding the gate open, at 500 / 1500 | 7.5 / 2.1 s a minute | 0 / 0 | 1.2 / 0.1 s a minute |
| clipped mic samples with the far end playing | 368 | 0 | 0 |

So the gentler notch keeps most of the gain, and a few leaks come back: the gate is held open
1.2 s a minute instead of 7.5. The mic also clipped at 0.8 s and 15.6 s, with no far end (the
start of each of the call's two recordings), and for 143 ms at 155.3 s, the call's last second,
with the far end at −50 dBFS: neither is echo.

To do:
1. **Into the firmware — done (2026-11-29):** esp-libs `2378e24`, Intercom `977d7bb`. Optional
   `audio_config` fields `playback_notch_hz`, `_db` and `_q`, saved, applied without a reboot,
   223 Hz, −10 dB, Q 6 by default; a refused setting leaves the notch as it was. On the bench, the
   first boot on the old NVS took the defaults, and an `audio_config` without the fields kept them.
2. **Per unit — done (2026-11-29):** the test web's Calibrate tuned every intercom (next steps,
   item 3). Only Woonkamer (intercom_10) keeps a notch, at 243 Hz; the rest are off. The bench
   unit's 227 Hz resonance was loose wires, now glued.
3. **The chamber echo:** a reverb the operator hears in the AFE output, probably past the
   canceller's ~128 ms filter. Minor; for later.

### W12 Start of call: the thump, the stale opening, the button's click and the previous call's end (ICOM-7)

**Done and released (2026-12-04).** Measured on
intercom_6 (v2) with `tools/echo-test/onset.py` (`f560133`, `c0f2d0a`; the harness README says
how to run it): `run` switches recording on and off from the console and captures each
recording's stream, AFE dump and serial log; `analyze` measures each one's first 1.5 s;
`compare` sets runs side by side, first after a restart against later; `session` records the
operator's real calls one by one, detached, the blanker alternating; `analyze-session` measures
those. Runs land in `/work/scratch/onset-runs/`, not kept.

**The symptoms, as ICOM-7 measured them in production recordings:**
- every call opens with a thump: the mic to about −24 000 (−2.6 to −2.7 dBFS) within 10 ms,
  held ~100 ms, below −36 dBFS by 250–410 ms, 80–99.9% of it below 100 Hz;
- a 3 ms full-scale pop with a 1–2 kHz ring, 0.24–0.89 s in;
- the first recording after a restart steps a second time, to ~−22 900 at ~0.41 s;
- later recordings open with a 38 ms chunk of the previous recording's tail (intercom_9's idle
  tone).

**1. The thump: the mic woke up at every call.** The INMP441 goes to standby whenever its I2S
clock stops, and the firmware started and stopped the mic's I2S channel with every recording
(`read_task` enabled it at the start and disabled it at the end). The datasheet
(DS-INMP441-00 rev 1.1): standby when SCK stops; normal operation 2^14 SCK cycles after SCK
restarts (16 ms at our 1.024 MHz); zero output for 2^18 SCK cycles after power-up (256 ms); the
DC-blocking high-pass corner scales with the sample rate.

On the bench, release `f5c2f21`, mic only, recording on and off from the console:
- the AFE's input (the mic after the gain, before the AFE) is zero for 23 ms, steps to
  −6.2 dBFS at 60 ms and settles by 0.35 s, 100% of it below 100 Hz, in every recording;
- with the AFE bypassed (`audio enable_audio_processing false`) the stream opens with the same
  step, so it is the mic's, not the AFE's;
- with the AGC off the stream peaks at −6.2 dBFS instead of −2.7: the AGC lifts it 3.5 dB. NS
  off changes nothing. The AFE stretches the decay to 0.43–1.40 s in some recordings;
- unchanged after 3 hard resets, a soft restart and 30 s gaps.

The second step came once, on the first recording after a flash, the mic unclocked since boot:
148 ms of zeros, the thump, then a second step at 0.385 s (0.423 s in the stream). It too is in
the mic's own samples.

**Fix (`de688b5`):** the channel is enabled once at boot, and one read task reads it from then
on and drops the blocks between recordings. The reference lines up against a time base counted
in mic frames from the enable, the overflows' dropped DMA buffers counted in (W6); the DMA
buffers are sized so each read takes whole ones, 256 frames. The read task logs each start's
mic frame and how late its read returned: −16 to +871 µs over the day, no drift, since the I2S
clock and `esp_timer` share the crystal.

| | before (`f5c2f21`) | after (`de688b5`) |
|---|---|---|
| recordings | 21: 4 first after a restart, 17 later | 12 |
| stream's first 100 ms, mean | −10.1 dBFS | −64 to −101, median −88 dBFS: the room's noise |
| first 1.5 s, peak | −2.7 dBFS in all | the room's sounds, −17 to −57 dBFS |
| share below 100 Hz | 100% | 2–92% (the room) |

**2. The stale opening: the AFE's delay.** The AFE's output lags its input: FD's canceller by
32 ms, VC's by 90, WebRTC NS by 6 more; the AGC, the NLP and the filter add none. Measured with
esp-sr 2.4.6 from the dump: FD 38.0 ms by default and 32 with NS off, VC 96 and 90. `6d74613`
(W9) dropped output frame n for input frame n, ignoring the lag, so each recording still opened
with the previous one's last 38 ms, and the first after a boot with 38 ms the new AFE made from
nothing. An `afe reset` before each recording turned the chunk into near-silence at −85 dBFS:
a new AFE has no tail.

**Fix (`dbfe9e6`):** the drop takes the delay, set with each AFE from its settings. Each stream
now starts exactly at the AFE output of its recording's first input frame, by exact sample match
against the dump (frame 608 after a reset, 1120 later). The firmware drops 38 ms after a reset
and 70 ms later (32 held back plus 38); 96 and 128 ms on VC.

**3. The pop: the button's release.** A ChatGPT call starts on a long press, which Controls
fires once the button has been held 500 ms, still down; the server then starts the recording,
so the release comes 0.2–0.9 s into the stream. Ruled out first: no pop in any of 33 mic-only
recordings, and the speaker's start and stop (streams of silence and of a −30 dBFS tone) leave
no transient.

Proved with the operator's real calls on the bench, recorded by `onset.py session`, the
firmware logging each button edge's frame:
- **Round 1** (6 calls, the blanker alternating): in all 4 calls with the blanker off, a pop
  within 60 ms of the release, 0.25–0.31 s in, the mic clipped (peak 0 dBFS, 8–25 clipped
  samples). The main click lies 2.0 ms before to 29.5 ms after the contact opens (13 clicks,
  presses and releases).
- **Fix (`ad9f542`):** a GPIO interrupt times the button's edges (`main/ButtonEdges`), and
  `main/ClickBlanker` zeroes the mic from 5 ms before to 35 ms after the release of a press
  held 500 ms or more, with 2 ms raised-cosine fades. It runs after the gain and before the
  AFE, so the AGC never hears the click. A short press (the hang-up) is logged, not blanked.
  The console's `click on|off` switches it until the next boot.
- One call in round 1 misread the long press as short: the level read at a burst's first edge
  was a bounce's. **Fix (`00dcba3`):** a burst's direction comes from where the burst before
  left the pin.
- **Round 2** (6 calls, the blanker on): all 6 releases blanked, the release window in the
  stream at −11.6 to −25.2 dBFS (blanker off: −2.7 to −3.1). But a smaller pre-click 11–59 ms
  *before* the contact opens (−2 to −29 dBFS above 700 Hz, rising 25–45 dB within 2 ms, gone
  in ~10 ms), in all 12 releases of both rounds, left a pop in 5 of 6.
- **Fix (`cc6b389`):** while the button is down in a recording, the read task holds the mic
  back by up to 4 blocks (128 ms). On a long press's release a detector looks for the
  pre-click over [edge − 80 ms, edge − 5 ms): the largest 1 ms bucket of |x[n] − x[n−1]|, if
  it is 20 dB or more over the window's median and −40 dBFS or more. It blanks 16 ms around
  it. Offline on the 12 calls: 12 of 12 found, and 1 hit on 106 speech windows without a
  button. The stream runs up to 128 ms late while the button is held, and catches up at the
  release.
- **Round 3** (5 calls on `cc6b389`; a sixth press fell during the flash): the pre-click found
  and blanked in the 2 calls where it was loud (−7 and −20 dBFS, 36 and 40 dB over the window);
  in the other 3 the window's largest bucket was −25 to −56 dBFS, 5–20 dB over, and left no pop.
  But in all 5 the release's blanking stopped at the end of the edge's block, 12–24 ms after the
  edge instead of 35, and in 1 of 5 the main click came 31 ms after the edge, past it: a pop at
  0.34 s, −0.6 dBFS. Cause: at the release the read task processed its 4 held blocks and the one
  just read at once. A block takes some 20 ms to process (the AFE's feed, mostly; up to 33 ms in
  the first recording after a boot), so the five took longer than the channel's default queue of
  6 DMA buffers, 96 ms, holds, and it overflowed: 32 buffers of 16 ms over the round, mic lost.
  The time base counts them, so the next block started past the window's end.
- **Fix (`dc75e9b`):** after a release the read task catches up 2 held blocks a read, and the
  queue has 12 buffers, 192 ms (6 KB more internal RAM; 75 KB were free). A line at each
  recording's end gives the blocks' processing times and the overflows. Shown with the console's
  new `button down|up` (`288afae`), which simulates the button's edges for the blanker only:
  `button down`, `recording on`, `button up` 0.25–0.9 s later, then a hang-up press and
  `recording off`. Before the fix: 3 overflows in each of 12 recordings, and the blanking cut
  short in 5. After it: 0 overflows and all 640 frames blanked in 18 of 18, half of them right
  after a reset (the worst case), with and without the dump. The mic-only `onset.py run` after
  a reset is unchanged: first 100 ms at −59 to −101 dBFS, stale opening 0 ms, no pops.
- **Round 4** (6 calls on `dc75e9b`): every release blanked whole, 640 frames; the pre-click
  found and blanked in 5 of 6 (−3 to −16 dBFS, 21–42 dB over the window), the sixth's window
  12 dB over at most; no click in the stream. The analysis flagged one stream "pop" 41 ms
  before a release: the voice's pitch peaks right after a pre-click blank, no 1–2 kHz ring, and
  nothing in the AFE's input. The release's window in the stream, over its surroundings: median
  −1.9 dB (round 1 with the blanker off: +6.6 dB, a pop in 4 of 4). No overflows; with the far
  end playing a block took 23–25 ms on average and up to 46.

**4. The previous call's end, carried into the next.** Between recordings the AFE is not fed,
and its output carries what it was fed last some 25–90 ms into what it makes of the next
recording's first frames. In rounds 1–4 the stream opened at −32 to −48 dBFS after a call
whose far end was still talking at the hang-up (its reference −40 to −45 dBFS in its last
150 ms), against −54 to −72 after one that had finished; the mic itself at −58 to −64. On the
bench, with a speech clip cut off by each stop (`onset.py run` and a player 1.5 s into each
recording, the operator's OK for speech): the stream's first 100 ms at −36 to −54 dBFS in 5 of
7, 7–35 dB over its later floor, peaks up to −17 dBFS in its first 10 ms.

**Fix (`917632c`):** after each recording the read task feeds the AFE 8 blocks, 256 ms, of
silence, mic and reference, and the fetch's task drops their output; a recording's stream now
ends at its last frame. Same test after it: the first 100 ms at −59 to −81 dBFS, at or below
the later floor, in 7 of 7. A flush of the live mic with a silent reference did not do: the
far end still playing in the room passed the AFE at −3 dBFS, and the next stream still opened
at −19 to −38. The first recording after a boot opens some 15 dB over its floor in both
builds, for its first 300 ms: a new AFE's suppressor learning the room.

**Before and after, the whole of W12:**

| | before | after |
|---|---|---|
| the thump, stream's first 100 ms (mic only) | −10.1 dBFS mean, peak −2.7 dBFS, 21 of 21 | −59 to −103 dBFS, the room's |
| the second step after a boot | once, the first recording after a flash | none since the clock runs from boot |
| stale opening | 38 ms of the previous recording's tail | 0 ms, by exact sample match |
| the button's release | a pop in 4 of 4 calls, mic clipped | no click in 6 of 6 (round 4) |
| the previous call's end | up to −17 dBFS in the first 10 ms | at or below the floor, 7 of 7 |

**The bench OTA check (CLAUDE.md), on `917632c`** with Enable OTA on for intercom_6: the
update check found `f5c2f21` against its own, installed it in 31 s, restarted, and the new
boot reached `Startup complete`.

**Speech at the call's open.** The operator talked as the green light came on. Speech starts
170–430 ms into the stream, the stream's speech onset within 0–30 ms of the mic's, with no
thump under it. When the release falls in a word, the blanking removes at most ~15 ms beyond
what the clipping click destroys.

**Left open, not this work's:**
- the hang-up press clips the mic too: its press and release clicks reach full scale in the
  stream's last 0.1–0.25 s. Carded as ICOM-9;
- ICOM-6, the fresh canceller after a boot (W5), and a new AFE's suppressor, which lets the
  room through some 15 dB louder for the first 300 ms after a boot;
- intercom_9's idle tone;
- the 50 Hz hum during playback.

Released 2026-12-04 by Firmware/Intercom #101, `a7c8464`.

## Needs the operator

- An OK for each audio session on the bench (W8's DMA, W5.2): the speaker plays.
- W7: the rulings the voice-assistant project puts to them.

Settled 2026-11-29: the notch shipped in `676abb5`, on by default, and a test mode tunes it
per unit (next steps, item 3). Its esp-libs commit was made from here, in the clone this
project's environments share, and is pushed from here.

## Progress log

- 2026-11-28 evening: plan written; bench added to this environment; UDP ports 5101/5102 published
  for the echo test. W1 done; W2 baseline; the state-JSON leak found and fixed; W3's A/B (21
  runs, 20:48–21:17 UTC), after which the operator called off audio for the evening; FD became the
  default; W8 and W9 items and W5.1's first part done without audio. Server items to Pilot. The
  operator ruled W11: cap the volume.
- 2026-11-29: the bench had intercom_3 on it in the #94 reset loop, which showed that no core
  dump is ever saved (W9). With intercom_6 back, W11.1 ran 5 runs (11:39–11:46 UTC, the
  operator's OK). In between, the operator glued a loose PCB back. Then 8 more at the operator's
  request (11:57–12:04, 0.4–1.0): the late leaks fell 12–28 dB. The operator capped the volume
  at the old 0.7 (−14.6 dB) and set every intercom to 0.8 (W11.2); `8ca0dda` makes those the
  defaults.
- 2026-11-29 afternoon: four ChatGPT calls on the bench, with `listen` (`340f113`). Double talk
  passed; W4 dropped. The rattle was a 225 Hz case resonance under ChatGPT's F0; a playback notch
  from the console took it out (call 3), and the operator chose −10 dB at Q 6 by ear (call 4).
  W9's coredump partition went into `partitions.csv` only (`aad9f1f`).
- 2026-11-29 evening: the notch went into the firmware (W11.3). The coredump partition over the
  air was planned and parked. W10's gates pass at HEAD, and two of its checks were settled from
  the logs and IDF's source. The operator gave leave to switch Enable OTA on the bench intercom
  for the OTA check, which passed: the candidate installed `43deb39` over the air, with 1348
  bytes of `main`'s stack left. On the operator's go, esp-libs and Intercom were pushed, and by
  17:17 UTC all eight intercoms with OTA on ran `676abb5` (W10 done). Then the main task's stack
  went to 8192 bytes for more margin, which passed its own bench OTA check, unpushed. The
  operator paused the plan, now tracked as ICOM-7.
- 2026-11-29 night: IntercomServer's test web gained Calibrate, which measures each intercom's
  resonance and proposes its notch (next steps, item 3). The rattle test with louder sweeps is
  parked. The operator calibrated the fleet: only Woonkamer (intercom_10) keeps a notch, at
  243 Hz. On the bench unit, gluing loose wires took away the 227 Hz resonance. The `416372c`
  release reached every intercom online; the bench unit runs `806a5c1`, with OTA off.
- 2026-12-04: the start of a call (W12, symptom 4), with the new `onset.py` (`f560133`). The
  thump was the INMP441 waking up at every recording, since the firmware stopped its clock
  between calls; the clock runs from boot now (`de688b5`), and the stream's first 100 ms went
  from −10.1 dBFS to the room's −88. The stale 38 ms opening was the AFE's delay, which the
  drop now takes (`dbfe9e6`). The pop was the push button's release, 0.2–0.9 s into the stream:
  two rounds of the operator's real calls (`onset.py session`, `c0f2d0a`) proved it, and the
  mic is blanked around the release (`ad9f542`, `00dcba3`) and its pre-click (`cc6b389`). Round
  3 showed the catch-up after a release overflowing the mic's DMA queue and cutting the blanking
  short; it catches up 2 blocks a read into a 192 ms queue now (`dc75e9b`). Round 4 found no
  click left, but the AFE carrying the previous call's end into the next stream's first 90 ms
  (up to −17 dBFS when the far end was cut off); it is flushed with silence after each call
  now (`917632c`). Bench OTA check passed on `917632c`, and the push released it. The hang-up
  click is ICOM-9.
