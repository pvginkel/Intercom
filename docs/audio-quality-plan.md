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

## Symptoms

1. The first word or few words of far-end audio come back as echo; after that it is acceptable.
2. A soft residual echo is always there.
3. ChatGPT has trouble hearing the operator.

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

### W1 Instrumentation — doing (2026-11-28 evening)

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

### W3 Echo canceller configuration (C2, C3, C5) — todo

A/B on the bench through W1d, each against W2:

1. `AFE_TYPE_FD` + `AEC_MODE_FD_HIGH_PERF`, `aec_nlp_level` AGGR, then VERYAGGR.
2. AGC compression gain 9 → 3–6 dB, or AGC off.
3. `aec_filter_length` 4 → 8, if the dump shows echo energy past the filter.

Done when the residual over the first 2 s and afterwards are both measurably lower and the chosen
setting is the firmware default. Near-end speech quality under double talk (the operator talking
over ChatGPT) needs the operator: with VERYAGGR it may chop.

### W4 Microphone gain (C4) — todo

If W2 shows clamped samples: `microphone_gain_bits` 3 → 2 (clips at ~108 dB SPL), with the
`min(bits, 16)` clamp from the old branch. Win the level back with the AGC or `afe_linear_gain`,
not with pre-AFE gain. Deployed intercoms keep their NVS value, so a changed default needs an
`audio_config` push to each, or a one-time migration.

### W5 Start of call (C3) — todo

After W3, check whether the first call after a boot still leaks. If it does: apply
`audio_config` without a reboot, so a settings change does not reset the canceller.

### W6 Mic RX overflow (C6) — todo, only if W1c counts any

Re-anchor `recording_time` when an overflow fires.

### W7 IntercomServer, ChatGPT input (C1, C7) — needs operator

Handed to Pilot's project `intercom-voice-assistant` (the move to GPT-Live-1.1, IntercomServer
slice 006) on 2026-11-28: Pilot added this list and a copy of this plan to the slice's record and
restarted its planning on it. Its outcome, and the before/after debug captures it asks pvginkel
for, are read there with the `pilot-projects` tools; Pilot does not write into this environment.
A change to this plan that matters to the server side is sent to Pilot in a conversation about
that project.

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

### W8 Hygiene from the old branch — todo

L4 and L8 cherry-pick from `6e0b7b6`; L3 is W1b; L5 (asserts → assignments) when W3 touches the
AFE setup anyway; `PLAYBACK_DMA_MS` 90 → 60 (`7de9c26`'s figure, not 30) with a check of
`audio_stats.output_underruns`, since an underrun shifts the reference for the rest of a stream.
After this, `origin/proposed-audio-improvements` holds nothing more to take.

### W9 Hygiene found on the way — todo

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
  next boot's `ESP_RST_PANIC`. A common trigger (Wi-Fi, the broker) is likely. Worth a core dump
  to flash, reported at the next boot, so the next one can be decoded.
- The AFE's last 16–48 ms of a recording is sent at the start of the next one: flush the AFE on
  `start()`. This is a small onset artefact of the kind the voice-assistant project suspects.

- `sys_evt` (the default event loop task) has 288 of 2304 bytes of stack left: raise
  `CONFIG_ESP_SYSTEM_EVENT_TASK_STACK_SIZE` to 3584 before the next release. The main task had
  1980 of 6144 left with OTA off; the update check runs on it, so measure it with OTA on too.
- A restart runs the shutdown handlers twice (the MQTT disconnect during shutdown makes esp-mdm
  call `esp_restart()` again). Harmless so far.
- The local `sdkconfig` is untracked and never regenerated by the build; this environment's was
  stale (power management on, UDP mailbox 6). It was deleted and regenerated on 2026-11-28. CI
  starts clean, so releases were not affected. Delete `sdkconfig` after changing
  `sdkconfig.defaults` or an esp-libs component's defaults.
- Optional: ESP-IDF may be upgraded (operator, 2026-11-28). Nothing in this plan needs it; esp-sr
  is a separate component. If done, it changes the Jenkinsfile pin and the environment's
  `esp-idf` catalog tool together.

### W10 Release — needs operator

Bench OTA check (CLAUDE.md), then push on the operator's go, then watch the intercoms come up.

## Needs the operator

- W3: a double-talk check, talking over ChatGPT on the bench intercom.
- W7: every IntercomServer/IntercomDeploy change.
- W10: the push.

## Progress log

- 2026-11-28 evening: plan written; bench added to this environment; UDP ports 5101/5102 published
  for the echo test. W1a done.
