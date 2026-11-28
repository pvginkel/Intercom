# Audio pipeline review

Review of the Intercom firmware's audio processing and streaming, requested 2026-07-12.
Motivation: streaming generally works, but the device occasionally produces small
hiccups, and the operator wanted a check for missed code or configuration that would
improve audio quality. The reviewed tree is commit `4b77e9c`; file/line references in
the findings refer to that state.

Scope: everything from the INMP441 microphone to the UDP wire and back to the speaker —
`I2SRecordingDevice`, `I2SPlaybackDevice`, `AudioMixer`, `AutoVolume`, `RingBuffer`,
`UDPServer`, `Device`/`Application` wiring, `sdkconfig.defaults`, and the WiFi setup in
`esp-network-support`.

## Status

2026-11-28: the playback path moved onto esp-libs' `esp-audio-support` component (`e41bc86`,
with esp-libs `072e1fb` and `d1a9c19`), and Firmware/Intercom #94 released it. The findings'
file and line references are to `4b77e9c`. `I2SPlaybackDevice`, `AudioMixer`,
`main/AutoVolume` and `UDPServer` are gone since then, and `Device` holds an `AudioPlayer`.

Of the recommended order of work, R0 to R5 are done. R6 and R7 are open.

[../audio-quality-plan.md](../audio-quality-plan.md) is the plan from here on: it takes up R6, R7 and the
Open findings below, and the work for the echo and microphone symptoms.

### Closed

- H1: `AudioPlayer::listen()` turns Wi-Fi modem power save off.
- H2 and Q6: the stream buffer places each packet by its counter. A lost packet plays as
  silence in its place, faded over 4 ms on each side so it is heard as a dip rather than a
  click. A reordered packet still lands in its place, and a packet that does not fit is
  dropped whole.
- H3: a stream that runs dry plays silence for a 500 ms grace before the output stops.
- H4: `sdkconfig.defaults` turns power management off.
- H5: the component's `sdkconfig.defaults` queues 32 datagrams, and its receiver's task runs
  above the output's.
- Q3, Q4 and Q5: the volume is a stage of its own after AutoVolume. It applies with AutoVolume
  off, and a change of it leaves AutoVolume alone. AutoVolume ramps its gain across the block
  and has no look-ahead.
- L2: `sdkconfig.defaults` no longer turns on the I2S driver's debug log.
- L7, for the speaker: `main/AutoVolume.cpp` is gone, and the component's AutoVolume rounds.
- O7 (R0): `get_state()` carries the player's counters in `audio_stats`.
- L4, L5 and L8, later on 2026-11-28: `I2SRecordingDevice::start()` returns whether it started
  the recorder; the AFE setup sets what the firmware relies on (AEC on, SE and WakeNet off, and
  the settings in `AfeSettings`) instead of asserting esp-sr's defaults; the README points at
  `main/board_config.h` for the pins. `microphone_gain_bits` is clamped to 16 where it applies.

The same change also did these, which are not findings:

- The mic audio goes out through `AudioPlayer::send()`, from port 11106, the port the stream
  comes in on. IntercomServer drops mic audio from any other port.
- `playing` follows the player's `on_playing_changed`, so it stays on through the 500 ms
  grace after a stream ends.
- Volume 0 mutes. It was -30 dB.
- `get_state()` no longer lists `playback_target_db` twice.
- The unused `DEVICE_AUDIO_CHUNK_MS` Kconfig option is gone.

### Verified

On a v2 board, with 16 kHz streams from ToiletAutomation's
`tools/send-audio.py --rate 16000 --test-signal`:

- 60 s clean: 3000 packets, with no gaps, underruns or DMA underruns.
- 60 s with 1% of packets dropped: 37 gaps filled for 37 dropped, and nothing else. Before the
  fade it crackled, and with the fade it sounded fine.
- 60 s with 2% of packets reordered: 60 put back in order, with no gaps.
- Two streams 1 s apart: the output stopped and started cleanly.

The AEC was checked on the intercom simulation bench, and it was no worse than before.

Not checked:

- free internal heap and PSRAM with the AFE running, because the log has no figures and there
  is no console command for them;
- the v1 build on a board. It compiles, and it differs from v2 only in its Wi-Fi TX power.

### Open

- Q1 and Q2: the record path's microphone gain and auto-volume release.
- L1: the record path.
- L3: the AFE-input dump still uses the wrong buffer names. It sends through
  `_player.send()` now.
- L7, for the record path: `I2SRecordingDevice::scale_sample` truncates.
- L6 and R7: `PLAYBACK_DMA_MS` in `main/Device.cpp` stays at 90 ms. The component sizes the DMA
  in time (`dma_ms`), so a try is a one-line change, and `audio_stats` counts the DMA's
  underruns. `audio_buffer_ms`, the lead, is already a setting over MQTT.

Documents:

- **[pipeline-overview.md](pipeline-overview.md)** — how the pipeline actually works
  end-to-end (data flow, AEC reference timing, latency budget, task layout). Written as a
  reference, since audio isn't your home turf.
- **[findings.md](findings.md)** — all findings with severity, file/line references, and
  concrete fixes.

## Verdict

The architecture is genuinely good. The AEC reference-timing design (timestamped
reference samples synced against the recording clock) is the hard part of a device like
this and it is done correctly; the buffers and locking are sound; audio memory is
correctly pinned to internal RAM; and runtime-tunable audio config over MQTT is a feature
many commercial devices lack. Nothing here is structurally wrong.

The reported hiccups are most likely **not** "just what a device like this does." Three
independent causes stack up, all fixable:

1. **WiFi modem sleep is on** (H1) — the ESP-IDF default. The radio naps between beacons
   and incoming audio arrives in bursts with gaps that can reach your entire 200 ms
   jitter budget. One line to fix: `esp_wifi_set_ps(WIFI_PS_NONE)`.
2. **Every lost or reordered packet permanently shrinks the jitter buffer** (H2). The
   mixer appends packets back-to-back, so a loss shifts the whole stream earlier instead
   of leaving a 20 ms gap. Margin erodes until the stream underruns, hiccups, and
   rebuffers — the classic "fine for a while, then a stumble" signature.
3. **An underrun costs ~300 ms, not 20 ms** (H3) — playback tears down and restarts with
   a full DMA silence preload plus the 200 ms jitter lead.

Secondary suspects: dynamic frequency scaling enabled under a real-time AEC workload
(H4) and the 6-packet lwIP UDP mailbox (H5).

## Recommended order of work

| # | Action | Effort | Finding |
|---|---|---|---|
| R0 | Add drop/underrun/stale counters to `get_state()` so effects are measurable | small | O7 |
| R1 | `esp_wifi_set_ps(WIFI_PS_NONE)` after WiFi start | one line | H1 |
| R2 | `CONFIG_LWIP_UDP_RECVMBOX_SIZE=32`; drop `CONFIG_PM_ENABLE` and `CONFIG_I2S_ENABLE_DEBUG_LOG` from `sdkconfig.defaults` | config only | H4, H5, L2 |
| R3 | Sequence-based packet placement in `AudioMixer` (loss → silence gap, reorder tolerated, margin stable) | the one real rework | H2, Q6, L1 |
| R4 | Grace period on underrun instead of stop/restart | small | H3 |
| R5 | Playback polish: per-sample gain ramp, no reset on volume change, volume applied when AGC is off | small each | Q3–Q5 |
| R6 | Record path: lower `microphone_gain_bits`, fix auto-volume release time constant | small | Q1, Q2 |
| R7 | Latency reclaim once stable: smaller DMA preload, then try `audio_buffer_ms` ≈ 100 | small | L6 |

R0–R2 are an evening's work including flashing, and I'd expect them alone to noticeably
reduce the hiccups. R3 is the one change that needs real design care; findings H2/L1
sketch the approach including the edge cases.

Quick hygiene fixes independent of the above: the AFE-input dump doesn't compile (L3),
`start()` returns the wrong value (L4), AFE config asserts should be assignments (L5),
README pin table is stale (L8).
