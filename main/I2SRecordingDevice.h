#pragma once

#include <atomic>

#include "AfeDump.h"
#include "AfeSettings.h"
#include "AudioConfiguration.h"
#include "AudioPlayer.h"
#include "ButtonEdges.h"
#include "Callback.h"
#include "Mutex.h"
#include "RingBuffer.h"
#include "Signal.h"
#include "Span.h"
#include "driver/i2s_std.h"
#include "esp_afe_sr_iface.h"
#include "esp_afe_sr_models.h"

class ClickBlanker;

// What the recording device has counted since boot.
struct RecordingStats {
    // Microphone samples the pre-AFE gain took past 16 bits, which the clamp clipped (cause C4).
    uint32_t mic_clamped;
    // Times the microphone's I2S RX DMA queue overflowed and the driver dropped a block, which shifts
    // the microphone against the reference until the next start (cause C6).
    uint32_t mic_rx_overflows;
    // The AFE dump's datagrams, sent and dropped.
    uint32_t dump_sent;
    uint32_t dump_dropped;
};

class I2SRecordingDevice {
    i2s_chan_handle_t _chan;
    // The frames of a DMA buffer, which an RX overflow drops.
    uint32_t _dma_frame_num{};
    // When begin() enabled the channel, taken as the time of its first frame.
    int64_t _mic_start_time{};
    srmodel_list_t *_models;
    // The AFE, which the fetch's task recreates when its settings change. The read task feeds it and
    // fills the work buffer under _afe_lock, which the recreate holds.
    const esp_afe_sr_iface_t *_afe_handle;
    esp_afe_sr_data_t *_afe_data;
    SemaphoreHandle_t _afe_lock{};
    AfeSettings _afe_settings{};
    // +1 per recreate, so the read task starts its chunk over.
    uint32_t _afe_generation{};
    // The frames fed to this AFE. The fetch's task fetches only what they made.
    atomic<uint32_t> _fed_frames{};
    // The first frame the recording fed, set under _afe_lock before its first feed. The output of the
    // frames before it, the end of the previous recording's flush that the AFE held back until this one
    // fed it, or a new AFE's first: the fetch's task drops it.
    atomic<uint32_t> _recording_start_frame{};
    // Once the recording stopped, the frame after its last one, which the read task sets before it
    // flushes the AFE: the fetch's task drops the output of the frames from there on.
    atomic<uint32_t> _recording_end_frame{};
    atomic<bool> _recording_ended{};
    // How many frames the AFE's output lags its input (afe_delay_frames()), set with the AFE.
    atomic<uint32_t> _afe_delay_frames{};
    // A feed, or a recreate to do, for the fetch's task.
    Signal _afe_fed;
    // A recreate the fetch's task is to do, under _lock.
    struct AfeRequest;
    shared_ptr<AfeRequest> _afe_request;
    atomic<bool> _afe_request_pending{};
    atomic<bool> _begun{};
    // The read task, which runs from begin() on, takes the blocks into a recording while it is set.
    atomic<bool> _recording{};
    Callback<bool> _recording_changed;
    Mutex _lock;
    Signal _signal;
    Callback<Span<uint8_t>> _data_available;
    RingBuffer _feed_buffer;
    int64_t _feed_buffer_end_time{};
    int16_t *_work_buffer{};
    size_t _work_buffer_len{};
    size_t _work_buffer_capacity{};
    int16_t *_reference_buffer;
    // A read's bytes: the read task reads blocks of a feed chunk (HeldBlocks).
    size_t _read_buffer_len;
    // From the audio configuration, also while recording (apply_audio_configuration()), or the console's
    // runtime override of the gain.
    atomic<uint8_t> _microphone_gain_bits;
    atomic<bool> _auto_volume_enabled;
    atomic<float> _smoothing_factor;
    bool _enable_audio_processing;
    AfeDump _dump;
    atomic<uint32_t> _mic_clamped{};
    atomic<uint32_t> _mic_rx_overflows{};
    // The push button's edges, for the click blanker (ClickBlanker), which the console turns off and on.
    const ButtonEdges *_button_edges{};
    atomic<bool> _click_blanking{true};

public:
    I2SRecordingDevice() = default;

    // `button_edges` times the push button for the click blanker.
    void begin(const AudioConfiguration &audio_config, const ButtonEdges &button_edges);
    // Takes the settings of `audio_config` that apply at once, also while recording: the pre-AFE gain
    // (microphone_gain_bits) and the auto-volume (recording_auto_volume_enabled and
    // recording_smoothing_factor). The others take a restart.
    void apply_audio_configuration(const AudioConfiguration &audio_config);
    void on_recording_changed(function<void(bool)> func) { _recording_changed.add(func); }
    bool is_recording() { return _recording; }
    bool start();
    bool stop();
    void on_data_available(function<void(Span<uint8_t>)> func) { _data_available.add(func); }
    // The echo canceller's reference, from the player's played-samples tap (I2SOutputTap), on the
    // output's task: what plays from `time_us` on, and a reset when the output starts or stops.
    void reset_feed_buffer();
    void feed_reference_samples(const int16_t *samples, size_t count, int64_t time_us);
    // The AFE dump (AfeDump), from the app's task. Off at boot.
    esp_err_t start_dump(const sockaddr_in &target) { return _dump.start(target); }
    void stop_dump() { _dump.stop(); }
    bool is_dumping() const { return _dump.is_started(); }
    sockaddr_in get_dump_target() { return _dump.get_target(); }
    RecordingStats get_stats() const;

    // The AFE's settings and the pre-AFE gain, for the bench (the console's afe command): at runtime
    // only, not saved. From any task but the audio ones, once begun.
    AfeSettings get_afe_settings();
    // Recreates the AFE with `settings`, which may equal the current ones for a fresh echo canceller,
    // and waits for it. On a failure the AFE is recreated with the settings it had.
    esp_err_t set_afe_settings(const AfeSettings &settings);
    uint8_t get_microphone_gain_bits() const { return _microphone_gain_bits; }
    void set_microphone_gain_bits(uint8_t bits) { _microphone_gain_bits = bits; }
    bool is_begun() const { return _begun; }
    // Whether the release of a long press is blanked, and its pre-click with it (ClickBlanker), for the
    // bench (the console's click command): at runtime only, not saved, on at boot. From any task; it
    // applies from the next edge. The read task holds back the microphone while the button is down
    // either way.
    void set_click_blanking(bool on) { _click_blanking = on; }
    bool is_click_blanking() const { return _click_blanking; }

private:
    // The read task's, in the .cpp: a block as read, the pre-AFE gain, what it keeps of a recording,
    // and the blocks it holds back.
    struct MicBlock;
    struct MicGain;
    struct RecordingState;
    class HeldBlocks;

    void read_task();
    void process_block(RecordingState &recording, ClickBlanker &blanker, const MicBlock &block, bool flush = false);
    void forward_task();
    void begin_i2s(uint32_t read_frames);
    void begin_afe();
    esp_err_t create_afe(const AfeSettings &settings);
    void recreate_afe();
    static int16_t gain_sample(int32_t raw, const MicGain &gain, float &smoothed_peak, uint32_t &clamped);
    static int32_t scale_sample(int32_t sample, float smoothing_factor, float &smoothed_peak);
};
