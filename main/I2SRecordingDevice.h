#pragma once

#include <atomic>

#include "AfeDump.h"
#include "AudioConfiguration.h"
#include "AudioPlayer.h"
#include "Callback.h"
#include "Mutex.h"
#include "RingBuffer.h"
#include "Signal.h"
#include "Span.h"
#include "driver/i2s_std.h"
#include "esp_afe_sr_iface.h"
#include "esp_afe_sr_models.h"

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
    srmodel_list_t *_models;
    const esp_afe_sr_iface_t *_afe_handle;
    esp_afe_sr_data_t *_afe_data;
    atomic<bool> _recording{};
    Callback<bool> _recording_changed;
    Mutex _task_lock;
    Mutex _lock;
    Signal _signal;
    Callback<Span<uint8_t>> _data_available;
    RingBuffer _feed_buffer;
    int64_t _feed_buffer_end_time{};
    int16_t *_work_buffer;
    size_t _work_buffer_len;
    int16_t *_reference_buffer;
    void *_read_buffer;
    size_t _read_buffer_len;
    uint8_t _microphone_gain_bits;
    bool _auto_volume_enabled;
    float _smoothing_factor;
    bool _enable_audio_processing;
    AfeDump _dump;
    atomic<uint32_t> _mic_clamped{};
    atomic<uint32_t> _mic_rx_overflows{};

public:
    I2SRecordingDevice() = default;

    void begin(const AudioConfiguration &audio_config);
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

private:
    void read_task();
    void forward_task();
    void begin_i2s();
    void begin_afe();
    int32_t scale_sample(int32_t sample, float &smoothed_peak);
};
