# Audio pipeline overview

This document describes how audio actually flows through the firmware. It is the reference for
the findings in [findings.md](findings.md), which refer to the reviewed tree (`4b77e9c`).

Since 2026-11-28 the playback path is esp-libs' `esp-audio-support` component, and this document
describes it as it is now. The findings that change closed are listed in the review's
[README](README.md#status).

## Hardware

- **Microphone**: INMP441 MEMS mic (24-bit samples in a 32-bit I2S frame), on `I2S_NUM_1`,
  mono, left slot.
- **Speaker**: I2S amplifier (MAX98357-class) on `I2S_NUM_0`, 16-bit mono,
  MSB/left-justified slot format.
- **Sample rate**: 16 kHz everywhere (enforced by a compile-time check in `support.h`).
- **Transport**: raw PCM over UDP on port 11106, 4-byte big-endian packet counter header,
  no compression. 16 kHz × 16 bit mono ≈ 256 kbit/s per stream plus UDP/IP overhead —
  fine on a LAN.

## Record path (mic → network)

```mermaid
flowchart LR
    MIC[INMP441\nI2S_NUM_1] -->|32-bit frames| RT[read_task\ncore 1, prio 5]
    RT -->|"16-bit mic + reference\ninterleaved stereo"| AFE[esp-sr AFE\nAEC + NS + AGC\ncore 1]
    AFE -->|processed mono| FT[forward_task\ncore 0, prio 5]
    FT -->|"UDP packets\n(4-byte seq + PCM)"| NET[remote endpoints]
    PB[i2s_output task\nplayed-samples tap] -->|reference samples\n+ timestamps| FB[(feed ring buffer\n2 × audio_buffer_ms)]
    FB --> RT
```

1. `read_task` (`I2SRecordingDevice.cpp`) blocks on `i2s_channel_read()`, one AFE feed
   chunk at a time. Each raw 32-bit frame is shifted into a 16-bit sample:
   `(sample << 1) >> (16 - microphone_gain_bits)`. With the default
   `microphone_gain_bits = 3` this keeps the top 19 bits of the 24-bit mic range and
   clamps to `int16` (see finding Q1 on clipping).
2. An optional per-sample "auto volume" (`scale_sample`) compresses peaks above
   full-scale down into 16 bits. Disabled by default.
3. The mic samples are interleaved with **reference samples** (what the speaker is
   currently playing) into a stereo buffer and fed to the esp-sr AFE, configured as
   `"MR"` (one mic + one reference) with:
   - AEC (echo cancellation) in `AEC_MODE_VOIP_HIGH_PERF`, filter length 4
   - NS (noise suppression) enabled
   - AGC (WebRTC) enabled, target −3 dBFS, 9 dB compression gain
   - VAD and WakeNet disabled
4. `forward_task` fetches processed audio from the AFE and hands it to
   `Device::send_audio()`, which prefixes a 4-byte packet counter and sends it via UDP
   to every registered endpoint.
5. When `enable_audio_processing` is false, the AFE is bypassed: the interleaving
   loop emits mic samples only and `send_audio` is called directly from `read_task`.

### AEC reference timing

This is the subtlest part of the design and it is fundamentally sound:

- The player's output task computes the wall-clock time (`esp_timer`) at which each
  playback block will actually come out of the DAC (channel-enable time + preloaded
  samples). Its played-samples tap hands the post-volume samples plus that timestamp to
  `feed_reference_samples`, which pushes them into a ring buffer. The tap's reset, when
  the output starts or stops, goes to `reset_feed_buffer`.
- `read_task` anchors its own wall-clock time at `i2s_channel_enable()` and advances it
  by exact sample counts. On every chunk it aligns the head of the reference ring buffer
  with the current recording time (skipping stale samples) and interleaves the matching
  reference samples; zeros when nothing is playing.
- Both I2S peripherals derive their clocks from the same PLL, so record and playback
  cannot drift relative to each other. The wall-clock anchors are only used to establish
  the initial offset, which the AEC's adaptive filter then absorbs.

## Playback path (network → speaker)

The playback path is esp-libs' `esp-audio-support`: an `AudioPlayer` with its
`StreamBuffer`, `AutoVolume` and `Gain`, out on an `I2SOutput`, in on a `UDPReceiver`.
`Device::begin_player()` configures it from the audio configuration. The component's
README documents it in full.

```mermaid
flowchart LR
    NET[UDP packets] --> UR[udp_receiver task\nprio 8]
    UR -->|push| SB[(StreamBuffer\nring of audio_buffer_ms + 800 ms\nin PSRAM, a stream per source)]
    SB -->|20 ms blocks| OT[i2s_output task\nprio 7]
    OT -->|AutoVolume, then Gain| I2S[I2S_NUM_0\nDMA → speaker]
    OT -->|tap: samples + time| REC[recording device]
```

1. `AudioPlayer::listen()` turns Wi-Fi modem power save off and opens port 11106. The
   microphone goes out from the same socket (`Device::send_audio()` through
   `AudioPlayer::send()`), because IntercomServer takes it only from the endpoint the
   device advertises.
2. A stream's first packet starts the output. The `StreamBuffer` places it
   `audio_buffer_ms` (the lead, 200 ms) ahead of the read position, and each later packet
   where its counter puts it. A lost packet plays as silence in its place, and a late one
   fills its place if it comes in time. A jump in the counter bigger than the ring starts
   a new stream. Each source (IP:port) has a stream of its own, and the streams mix by
   adding, saturating.
3. The output's task preloads the DMA with silence (6 buffers of 240 frames, 90 ms),
   enables the channel, then writes 20 ms blocks, paced by the blocking
   `i2s_channel_write()`.
4. Each block goes through `AutoVolume` when `playback_auto_volume_enabled` is on: block
   RMS detector → soft-knee downward gain toward `playback_target_db` (default −14 dBFS)
   with attack/hold/release, ramped across the block, and a limiter at −0.1 dBFS. Then the
   notch, a peaking cut on the case's resonance (`playback_notch_hz`, `_db`, `_q`), unless
   its gain is 0. Then `Gain` applies the volume, mapped from 0–1 onto `volume_scale_low` to
   `volume_scale_high` (−30…−8 dB). 0 mutes. The volume applies with AutoVolume off too.
5. The played-samples tap hands each block, as it is written, to the recording device as
   the AEC reference.
6. A stream that runs dry plays silence for a 500 ms grace while it waits for its next
   packet. A packet within the grace resumes the stream, the lead ahead, and counts an
   underrun. After the grace the stream has ended: the DMA drains and the channel stops.
7. The output's start and stop change `playing`, which goes to Home Assistant from the
   app's task. The state also carries `audio_stats`, the player's counters since boot:
   packets, gaps filled, reordered, late or duplicate, overflows, underruns, DMA
   underruns, and the socket's datagrams and errors both ways.

## Latency budget (defaults)

| Stage | Approx. |
|---|---|
| Sender: AFE chunk aggregation | 15–35 ms |
| Network (LAN) | 1–5 ms |
| Jitter-buffer lead (`audio_buffer_ms`) | 200 ms |
| DMA silence preload (6 desc × 240 frames, `PLAYBACK_DMA_MS`) | ~90 ms |
| Playback chunk | 20 ms |
| **Total mouth-to-ear** | **~330–350 ms** |

Acceptable for announcements/door-intercom use; on the high side for a two-way
conversation. See finding L6 for where it can be reclaimed: the DMA is sized in time now,
so trying 30 ms is a change to `PLAYBACK_DMA_MS` in `Device.cpp`.

## Tasks and cores

| Task | Core | Prio | Role |
|---|---|---|---|
| `read_task` | 1 | 5 | I2S mic read, scaling, AFE feed |
| AFE internal task | 1 | esp-sr default | AEC/NS/AGC processing |
| MQTT | 1 | — | `CONFIG_MQTT_USE_CORE_1` |
| `forward_task` | 0 | 5 | AFE fetch → UDP send |
| `i2s_output` | any | 7 | stream buffer → AutoVolume → Gain → I2S, the tap |
| `udp_receiver` | any | 8 | recvfrom → stream buffer |
| WiFi | 0 | 23 | ESP-IDF stack |
| lwIP | any | 18 | ESP-IDF stack |

The recording buffers are allocated with `MALLOC_CAP_INTERNAL`. The player's ring is in
PSRAM: it is 32 KB at the default lead, internal RAM goes to the AFE, WiFi, TLS and the task
stacks, and the output reads the ring a block at a time.

## Runtime configuration

`AudioConfiguration` is delivered over MQTT (`audio_config` topic) and persisted to NVS. The
microphone's settings and the notch apply at once; a change of any other restarts the device.
Every field is required but the notch's three: one an `audio_config` omits keeps the unit's
value. Defaults (from `Device::load_state()`):

| Setting | Default | Meaning |
|---|---|---|
| `volume_scale_low/high` | −30 / −8 dB | the range in dB the volume maps onto; 0 mutes |
| `enable_audio_processing` | true | AFE (AEC+NS+AGC) on record path |
| `audio_buffer_ms` | 200 | the stream buffer's lead; its ring is this plus 800 ms |
| `microphone_gain_bits` | 3 | extra headroom bits kept above 16 (see Q1) |
| `recording_auto_volume_enabled` | false | per-sample peak compressor on mic |
| `recording_smoothing_factor` | 0.1 | its per-sample decay (see Q2) |
| `playback_auto_volume_enabled` | true | AutoVolume on the speaker path |
| `playback_target_db` | −14 dBFS | AGC target |
| `playback_notch_hz` | 223 Hz | the speaker notch's centre, on the bench case's 225 Hz resonance |
| `playback_notch_db` | −10 dB | its cut; 0 turns it off |
| `playback_notch_q` | 6 | its width |
