#include "support.h"

#include "I2SRecordingDevice.h"

#include <algorithm>

#include "ClickBlanker.h"
#include "defer.h"

LOG_TAG(I2SRecordingDevice);

// How long a fetch waits for the AFE's output. The fetch's task fetches only what has been fed, so it
// waits only if the AFE holds output back.
static constexpr TickType_t FETCH_TIMEOUT = pdMS_TO_TICKS(100);
// How long set_afe_settings() waits for the recreate: a fetch's time-out, a feed, and the AFE's
// destroy and create.
static constexpr uint32_t AFE_RECREATE_TIMEOUT_MS = 5000;
// The read task feeds the AFE, which takes a significantly larger than normal stack.
static constexpr uint32_t READ_TASK_STACK_SIZE = 8192;

// The time `frames` microphone frames take, in integer math: the time base counts frames from boot,
// and a sum of rounded block durations would add up an error over the hours the channel runs.
static int64_t frames_to_us(uint64_t frames) { return (int64_t)(frames * 1000000 / CONFIG_DEVICE_I2S_SAMPLE_RATE); }

// How many frames the AFE's output lags its input: output frame n is made from input frame n minus
// this, so the first output frames of a recording are made from what was fed before it. Measured on
// the bench with esp-sr 2.4.6 at 16 kHz, from the AFE dump (tools/echo-test/onset.py, its D column):
// FD's canceller 32 ms, VC's 90 ms, and WebRTC NS 6 ms more; the AGC, the NLP and the filter length
// add none. An esp-sr upgrade measures it again.
static uint32_t afe_delay_frames(const AfeSettings& settings) {
    const uint32_t aec_ms = settings.type == AFE_TYPE_VC ? 90 : 32;
    const uint32_t ns_ms = settings.ns ? 6 : 0;

    return (aec_ms + ns_ms) * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
}

// A recreate for the fetch's task. The task shares it with the caller, so a caller that stopped
// waiting leaves it somewhere to put the result.
struct I2SRecordingDevice::AfeRequest {
    AfeSettings settings;
    Signal done;
    esp_err_t result{ESP_ERR_TIMEOUT};
};

void I2SRecordingDevice::begin(const AudioConfiguration& audio_config, const ButtonEdges& button_edges) {
    _button_edges = &button_edges;
    _enable_audio_processing = audio_config.enable_audio_processing;
    apply_audio_configuration(audio_config);

    _feed_buffer.initialize(AUDIO_BUFFER_LEN(audio_config.audio_buffer_ms * 2));

    _afe_lock = xSemaphoreCreateMutex();
    ESP_ERROR_ASSERT(_afe_lock);

    // It allocates the work buffer too.
    begin_afe();

    // The reads and the reference keep the boot's chunk size; a recreate changes only the work buffer.
    const auto feed_chunksize = _work_buffer_len / (2 * sizeof(int16_t));

    begin_i2s(feed_chunksize);
    _reference_buffer = (int16_t*)heap_caps_malloc(_work_buffer_len, MALLOC_CAP_INTERNAL);
    ESP_ERROR_ASSERT(_reference_buffer);

    // We keep the sample buffer equal to the feed buffer to keep latency down.
    _read_buffer_len = feed_chunksize * 1 /* mono */ * sizeof(int32_t);
    _read_buffer = heap_caps_malloc(_read_buffer_len, MALLOC_CAP_INTERNAL);
    ESP_ERROR_ASSERT(_read_buffer);

    FREERTOS_CHECK(xTaskCreatePinnedToCore(
        [](void* param) {
            ((I2SRecordingDevice*)param)->forward_task();

            vTaskDelete(nullptr);
        },
        "forward_task", CONFIG_ESP_MAIN_TASK_STACK_SIZE, this, 5, nullptr, 0));

    // The channel runs from here on, so the microphone goes through its start-up once, at boot, and not
    // at the start of every recording. The read task is there to empty its queue from the first block,
    // so it does not overflow.
    ESP_ERROR_CHECK(i2s_channel_enable(_chan));
    // We assume that we're taking samples from the moment we've enabled the channel.
    _mic_start_time = esp_timer_get_time();

    FREERTOS_CHECK(xTaskCreatePinnedToCore(
        [](void* param) {
            ((I2SRecordingDevice*)param)->read_task();

            vTaskDelete(nullptr);
        },
        "read_task", READ_TASK_STACK_SIZE, this, 5, nullptr, 1));

    _begun = true;
}

void I2SRecordingDevice::begin_i2s(uint32_t read_frames) {
    i2s_chan_config_t chan_config = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    // A read takes whole DMA buffers. The driver skips the rest of a buffer it has begun when a read
    // starts with its queue nearly full, and counts no overflow for it, so with reads ending inside a
    // buffer a late read would shift the time base read_task() keeps from boot. Halved down to about
    // the default's 240 frames, 15 ms: 256 for a read of 512.
    chan_config.dma_frame_num = read_frames;
    while (chan_config.dma_frame_num > 256 && chan_config.dma_frame_num % 2 == 0) {
        chan_config.dma_frame_num /= 2;
    }
    ESP_ERROR_CHECK(i2s_new_channel(&chan_config, NULL, &_chan));
    _dma_frame_num = chan_config.dma_frame_num;

    i2s_std_config_t rx_std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(CONFIG_DEVICE_I2S_SAMPLE_RATE),
        .slot_cfg =
            {
                .data_bit_width = I2S_DATA_BIT_WIDTH_32BIT,
                .slot_bit_width = I2S_SLOT_BIT_WIDTH_32BIT,
                .slot_mode = I2S_SLOT_MODE_MONO,
                .slot_mask = I2S_STD_SLOT_LEFT,
                .ws_width = 32,
                .ws_pol = false,
                .bit_shift = false,
                .left_align = true,
                .big_endian = false,
                .bit_order_lsb = false,
            },
        .gpio_cfg =
            {
                .mclk = I2S_GPIO_UNUSED,
                .bclk = (gpio_num_t)BOARD_MICROPHONE_SCK_PIN,
                .ws = (gpio_num_t)BOARD_MICROPHONE_WS_PIN,
                .dout = I2S_GPIO_UNUSED,
                .din = (gpio_num_t)BOARD_MICROPHONE_DATA_PIN,
                .invert_flags =
                    {
                        .mclk_inv = false,
                        .bclk_inv = false,
                        .ws_inv = false,
                    },
            },
    };
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(_chan, &rx_std_cfg));

    // In the I2S interrupt: the driver had no room in its queue for a received block and dropped the
    // oldest, a DMA buffer of _dma_frame_num frames, because read_task() fell behind. The read task
    // counts them into its time base.
    const i2s_event_callbacks_t callbacks = {
        .on_recv = nullptr,
        .on_recv_q_ovf = [](i2s_chan_handle_t, i2s_event_data_t*, void* user_ctx) -> bool {
            ((I2SRecordingDevice*)user_ctx)->_mic_rx_overflows++;
            return false;
        },
        .on_sent = nullptr,
        .on_send_q_ovf = nullptr,
    };
    ESP_ERROR_CHECK(i2s_channel_register_event_callback(_chan, &callbacks, this));
}

// The read task takes them at its next block.
void I2SRecordingDevice::apply_audio_configuration(const AudioConfiguration& audio_config) {
    _microphone_gain_bits = audio_config.microphone_gain_bits;
    _auto_volume_enabled = audio_config.recording_auto_volume_enabled;
    _smoothing_factor = audio_config.recording_smoothing_factor;
}

RecordingStats I2SRecordingDevice::get_stats() const {
    const auto dump = _dump.get_stats();

    return {
        .mic_clamped = _mic_clamped,
        .mic_rx_overflows = _mic_rx_overflows,
        .dump_sent = dump.sent,
        .dump_dropped = dump.dropped,
    };
}

void I2SRecordingDevice::begin_afe() {
    // Quick and dirty way to properly initialize an empty models data structure.
    // The first four bytes of the model partition is the number of models.
    int32_t model_count = 0;
    _models = srmodel_load(&model_count);

    // _models = esp_srmodel_init("model");

    // The console's afe command starts from these too, and goes back to them at the next boot.
    const auto& settings = AfeSettings::DEFAULTS;

    ESP_ERROR_CHECK(create_afe(settings));
}

// Creates the AFE with `settings`, and grows the work buffer to its feed chunk; on a failure it leaves
// both as they were. At boot, or on the fetch's task with the feed locked out (recreate_afe()).
esp_err_t I2SRecordingDevice::create_afe(const AfeSettings& settings) {
    const auto afe_config = afe_config_init("MR", _models, settings.type, AFE_MODE_HIGH_PERF);
    if (!afe_config) {
        return ESP_ERR_NO_MEM;
    }
    DEFER(afe_config_free(afe_config));

    // What the firmware relies on is set rather than taken from esp-sr's defaults for the type, which an
    // esp-sr upgrade may change (finding L5).

    /********** AEC(Acoustic Echo Cancellation) **********/
    // Whether to init aec
    afe_config->aec_init = true;
    // The mode of aec, the filter length and the nlp level: from the settings.
    // afe_config->aec_mode;
    // afe_config->aec_filter_length;
    // afe_config->aec_nlp_level;

    /********** SE(Speech Enhancement, microphone array processing) **********/
    // Whether to init se: there is one microphone.
    afe_config->se_init = false;

    /********** NS(Noise Suppression) **********/
    // Whether to init ns: from the settings.
    // afe_config->ns_init;
    // Model name of ns
    // afe_config->ns_model_name;
    // Model mode of ns
    // afe_config->afe_ns_mode;

    /********** VAD(Voice Activity Detection) **********/
    // Whether to init vad
    afe_config->vad_init = false;
    // The value can be: VAD_MODE_0, VAD_MODE_1, VAD_MODE_2, VAD_MODE_3, VAD_MODE_4
    // afe_config->vad_mode;
    // The model name of vad, If it is null, WebRTC VAD will be used.
    // afe_config->vad_model_name;
    // The minimum duration of speech in ms. It should be bigger than 32 ms, default: 128 ms
    // afe_config->vad_min_speech_ms;
    // The minimum duration of noise or silence in ms. It should be bigger than 64 ms, default:
    // 1000 ms
    // afe_config->vad_min_noise_ms;
    // The delay of the first speech frame in ms, default: 128 ms
    // If you find vad cache can not cover all speech, please increase this value.
    // afe_config->vad_delay_ms;
    // If true, the playback will be muted for vad detection. default: false
    // afe_config->vad_mute_playback;
    // If true, the vad will be used to choose the channel id. default: false
    // afe_config->vad_enable_channel_trigger;

    /********** WakeNet(Wake Word Engine) **********/
    // Whether to init wakenet: there is no wake word, and begin_afe() loads no models.
    afe_config->wakenet_init = false;
    // The model name of wakenet 1
    // afe_config->wakenet_model_name;
    // The model name of wakenet 2 if has wakenet 2
    // afe_config->wakenet_model_name_2;
    // The mode of wakenet
    // afe_config->wakenet_mode;

    /********** AGC(Automatic Gain Control) **********/
    // Whether to init agc, its compression gain and its target level: from the settings.
    // afe_config->agc_init;
    // afe_config->agc_compression_gain_db;
    // afe_config->agc_target_level_dbfs;

    /********** General AFE(Audio Front End) parameter **********/
    // Config the channel num of original data which is fed to the afe feed function.
    // afe_config->pcm_config;
    // The mode of afe， AFE_MODE_LOW_COST or AFE_MODE_HIGH_PERF
    // afe_config->afe_mode;
    // The mode of afe， AFE_MODE_LOW_COST or AFE_MODE_HIGH_PERF
    // afe_config->afe_type;
    // The preferred core of afe se task, which is created in afe_create function.
    afe_config->afe_perferred_core = 1;
    // afe_config->afe_perferred_core;
    // The preferred priority of afe se task, which is created in afe_create function.
    // afe_config->afe_perferred_priority;
    // The ring buffer size: the number of frame data in ring buffer.
    // afe_config->afe_ringbuf_size;
    // The memory alloc mode for afe. From Internal RAM or PSRAM
    // afe_config->memory_alloc_mode;
    // The linear gain for afe output the value should be in [0.1, 10.0]: from the settings. This value
    // acts directly on the output amplitude: out_linear_gain * amplitude.
    // afe_config->afe_linear_gain;
    // afe_config->debug_init;
    // If true, the channel after first wake-up is fixed to raw data of microphone
    // otherwise, select channel number by wakenet
    // afe_config->fixed_first_channel;

    settings.apply(*afe_config);

    const auto handle = esp_afe_handle_from_config(afe_config);
    if (!handle) {
        return ESP_ERR_NOT_SUPPORTED;
    }
    const auto data = handle->create_from_config(afe_config);
    if (!data) {
        return ESP_ERR_NO_MEM;
    }

    const auto feed_nch = handle->get_feed_channel_num(data);
    if (feed_nch != 2) {
        ESP_LOGE(TAG, "The AFE takes %d channels, not the microphone and the reference", feed_nch);
        handle->destroy(data);
        return ESP_ERR_NOT_SUPPORTED;
    }

    const size_t work_buffer_len = handle->get_feed_chunksize(data) * feed_nch * sizeof(int16_t);
    if (work_buffer_len > _work_buffer_capacity) {
        const auto work_buffer = (int16_t*)heap_caps_malloc(work_buffer_len, MALLOC_CAP_INTERNAL);
        if (!work_buffer) {
            handle->destroy(data);
            return ESP_ERR_NO_MEM;
        }

        heap_caps_free(_work_buffer);
        _work_buffer = work_buffer;
        _work_buffer_capacity = work_buffer_len;
    }

    _afe_handle = handle;
    _afe_data = data;
    _work_buffer_len = work_buffer_len;
    _afe_generation++;
    _fed_frames = 0;
    _recording_start_frame = 0;
    _afe_delay_frames = afe_delay_frames(settings);

    auto guard = _lock.take();
    _afe_settings = settings;

    return ESP_OK;
}

AfeSettings I2SRecordingDevice::get_afe_settings() {
    auto guard = _lock.take();

    return _afe_settings;
}

esp_err_t I2SRecordingDevice::set_afe_settings(const AfeSettings& settings) {
    if (!_begun) {
        return ESP_ERR_INVALID_STATE;
    }

    const auto request = make_shared<AfeRequest>();
    request->settings = settings;

    {
        auto guard = _lock.take();

        // One at a time.
        if (_afe_request) {
            return ESP_ERR_INVALID_STATE;
        }

        _afe_request = request;
        _afe_request_pending = true;
    }

    _afe_fed.signal();

    if (!request->done.wait(pdMS_TO_TICKS(AFE_RECREATE_TIMEOUT_MS))) {
        return ESP_ERR_TIMEOUT;
    }

    return request->result;
}

// On the fetch's task, so no fetch is under way, with the feed locked out: the read task drops its
// blocks meanwhile, but goes on reading them and the reference, so the two stay lined up.
void I2SRecordingDevice::recreate_afe() {
    shared_ptr<AfeRequest> request;
    {
        auto guard = _lock.take();

        request = std::move(_afe_request);
        _afe_request_pending = false;
    }

    if (!request) {
        return;
    }

    const auto start = esp_timer_get_time();

    xSemaphoreTake(_afe_lock, portMAX_DELAY);

    const auto previous = _afe_settings;

    _afe_handle->destroy(_afe_data);
    _afe_data = nullptr;

    const auto err = create_afe(request->settings);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Cannot create the AFE with the new settings: %s; going back to the previous ones",
                 esp_err_to_name(err));

        if (create_afe(previous) != ESP_OK) {
            ESP_LOGE(TAG, "Cannot create the AFE with the previous settings either; restarting");
            esp_restart();
        }
    }

    xSemaphoreGive(_afe_lock);

    ESP_LOGI(TAG, "Recreated the AFE in %d ms", (int)((esp_timer_get_time() - start) / 1000));

    request->result = err;
    request->done.signal();
}

int32_t I2SRecordingDevice::scale_sample(int32_t sample, float smoothing_factor, float& smoothed_peak) {
    // This logic implements a smoothing algorithm to dynamically
    // scale the raw samples to 16 bits.

    const auto abs_sample = abs((float)(sample));

    // Update the smoothed peak:
    // - If the current sample exceeds the current smoothedPeak, update immediately.
    // - Otherwise, decay the smoothed peak slowly.

    if (abs_sample > smoothed_peak) {
        smoothed_peak = abs_sample;
    } else {
        smoothed_peak = smoothed_peak * (1.0f - smoothing_factor) + abs_sample * smoothing_factor;
    }

    // Prevent division by zero or very small numbers.
    if (smoothed_peak < 1.0f) {
        smoothed_peak = 1.0f;
    }

    // Calculate the gain factor to map the smoothed peak to the 16-bit maximum.
    const auto gain = min(1.0f, float(INT16_MAX) / smoothed_peak);

    return int32_t(sample * gain);
}

bool I2SRecordingDevice::start() {
    bool result = false;

    {
        auto guard = _lock.take();

        if (_recording) {
            ESP_LOGE(TAG, "Starting recorder while device is still recording");
        } else {
            ESP_LOGI(TAG, "Starting recorder");

            result = true;
            // The read task, which runs from begin() on, starts the recording with the block it is reading.
            _recording = true;
        }
    }

    if (result) {
        _recording_changed.call(true);
    }

    return result;
}

bool I2SRecordingDevice::stop() {
    bool result = false;

    {
        auto guard = _lock.take();

        if (!_recording) {
            ESP_LOGE(TAG, "Stopping recorder while the device isn't recording");
        } else {
            ESP_LOGI(TAG, "Stopping recorder");

            result = true;
            // The read task drops the blocks from the one it is reading on.
            _recording = false;
        }
    }

    if (result) {
        _recording_changed.call(false);
    }

    return result;
}

void I2SRecordingDevice::reset_feed_buffer() {
    auto guard = _lock.take();

    _feed_buffer_end_time = 0;
    _feed_buffer.reset();
}

void I2SRecordingDevice::feed_reference_samples(const int16_t* samples, size_t count, int64_t time_us) {
    auto guard = _lock.take();

    // The ring buffer counts bytes, the tap samples.
    _feed_buffer.write((void*)samples, count * sizeof(int16_t));
    _feed_buffer_end_time = time_us + SAMPLES_TO_US(count);
}

// It reads the channel from begin() on, for as long as the device runs, and between recordings drops
// what it reads. start() and stop() only flip _recording.
void I2SRecordingDevice::read_task() {
    // The frames the channel has received since begin() enabled it, through the block just read, with
    // those the driver dropped: the time base the reference lines up against at each start. It runs on
    // from boot, so it holds only while the I2S clock and esp_timer share the crystal.
    uint64_t mic_frames = 0;
    // The overflows mic_frames has counted. The channel did not run before begin() enabled it.
    uint32_t counted_overflows = 0;

    // What the recording keeps, which its first block resets.
    auto recording = false;
    auto start_pending = false;
    size_t work_buffer_offset = 0;
    auto smoothed_peak = 1.0f;
    uint32_t afe_generation = 0;
    int64_t recording_time = 0;
    auto feed_buffer_synced = false;
    // On the heap: its history would take a good part of the stack the AFE's feed needs.
    const auto blanker = make_unique<ClickBlanker>(*_button_edges, _mic_start_time);

    while (true) {
        size_t read;
        ESP_ERROR_CHECK(i2s_channel_read(_chan, _read_buffer, _read_buffer_len, &read, portMAX_DELAY));
        const auto read_time = esp_timer_get_time();

        const auto samples = read / sizeof(int32_t);

        // Each overflow dropped a DMA buffer of the queue, which is read in order: most likely while
        // the task was busy with the previous block, so it is counted before this one.
        const uint32_t overflows = _mic_rx_overflows;
        mic_frames += (uint64_t)(overflows - counted_overflows) * _dma_frame_num;
        counted_overflows = overflows;

        const auto block_start_frame = mic_frames;
        mic_frames += samples;

        // Between recordings the block is dropped. The block whose read returned after start() or
        // stop() is the first one in or out.
        if (!_recording) {
            if (recording) {
                recording = false;

                // The chunk so far is not fed.
                _dump.skip_input(work_buffer_offset / 2);

                blanker->stop();

                ESP_LOGI(TAG, "Recording stopped");
            }

            continue;
        }

        if (!recording) {
            recording = true;
            start_pending = true;
            work_buffer_offset = 0;
            smoothed_peak = 1.0f;
            feed_buffer_synced = false;
            recording_time = _mic_start_time + frames_to_us(block_start_frame);

            // How long the block's last frame was in by the time its read returned. It takes at most a
            // DMA buffer and the task's latency. A trend over the hours means the I2S clock drifts
            // against esp_timer, and a step means frames lost that the overflows did not count.
            const auto lateness_us = read_time - (_mic_start_time + frames_to_us(mic_frames));

            ESP_LOGI(TAG,
                     "Recording starts at mic frame %" PRIu64 "; the block ended %" PRId64
                     " us before its read returned",
                     block_start_frame, lateness_us);

            blanker->start((int64_t)block_start_frame);
        }

        // Before the block goes in, so that the windows of the edges that came in during it cover it.
        blanker->begin_block((int64_t)block_start_frame, _click_blanking);

        size_t reference_read = 0;

        {
            auto guard = _lock.take();

            if (!feed_buffer_synced) {
                // Sync the feed buffer with the recording offset. If the current recording
                // time lies within the data buffered in the feed buffer, sync up the head
                // of the feed buffer with the recording time and take samples from it.

                auto feed_buffer_start_time =
                    _feed_buffer_end_time - SAMPLES_TO_US(_feed_buffer.available() / sizeof(int16_t));

                if (recording_time >= feed_buffer_start_time && recording_time <= _feed_buffer_end_time) {
                    // Sync up the head of the feed buffer with the recording time.
                    const auto skip = US_TO_SAMPLES(recording_time - feed_buffer_start_time) * sizeof(int16_t);

                    _feed_buffer.skip(skip);

                    feed_buffer_synced = true;
                }
            }

            if (feed_buffer_synced) {
                reference_read = _feed_buffer.read(_reference_buffer, samples * sizeof(int16_t));
                if (reference_read < samples * sizeof(int16_t)) {
                    feed_buffer_synced = false;
                }
            }
        }

        recording_time += SAMPLES_TO_US(samples);

        // While the fetch's task recreates the AFE, the block is dropped, with the chunk so far.
        if (xSemaphoreTake(_afe_lock, 0) != pdTRUE) {
            _dump.skip_input(work_buffer_offset / 2 + samples);
            work_buffer_offset = 0;
            blanker->end_block((int64_t)mic_frames, false);
            continue;
        }

        // The recording's first block the AFE takes. What the AFE still holds of the previous recording
        // is not sent (_recording_start_frame). Under the lock, so a recreate does not reset the count
        // in between, but without waiting for one, so the channel's queue does not overflow meanwhile.
        if (start_pending) {
            start_pending = false;
            _recording_start_frame = _fed_frames.load();
            afe_generation = _afe_generation;
        }

        // A recreated AFE may take another chunk size: the chunk starts over.
        if (afe_generation != _afe_generation) {
            afe_generation = _afe_generation;
            _dump.skip_input(work_buffer_offset / 2);
            work_buffer_offset = 0;
        }

        const auto reference_samples = reference_read / sizeof(int16_t);
        // The shift below is undefined past 16 bits, and an MQTT audio_config may set any.
        const uint8_t microphone_gain_bits = min<uint8_t>(_microphone_gain_bits, 16);
        const bool auto_volume_enabled = _auto_volume_enabled;
        const float smoothing_factor = _smoothing_factor;

        auto source = (int32_t*)_read_buffer;
        uint32_t clamped = 0;

        for (int i = 0; i < samples; i++) {
            // The INMP441 writes bits 1 through 24. To align this with a 32 bit value,
            // the shift would have to be (source << 1) >> 8. We however need to compress
            // the value into 16 bits. This is done with a smoothing algorithm.
            // The value of _microphone_gain_bits determines how much
            // bits we actually give the method. The full 24 bit range is too much (it
            // picks up far to low volume audio), so we clip the bottom here already.
            //
            // The result will be 24 bits compressed into (16 + _microphone_gain_bits)
            // bits.

            const auto raw_sample = (source[i] << 1) >> (16 - microphone_gain_bits);
            const auto scaled_sample =
                auto_volume_enabled ? scale_sample(raw_sample, smoothing_factor, smoothed_peak) : raw_sample;
            const auto clamped_sample = (int16_t)clamp<int32_t>(scaled_sample, INT16_MIN, INT16_MAX);
            if (clamped_sample != scaled_sample) {
                clamped++;
            }
            // After the gain and the clamp, so that it measures what the AFE would have taken, and
            // before the AFE, so that the AGC never hears the button's click.
            const auto sample = blanker->process((int64_t)(block_start_frame + i), clamped_sample);

            const auto reference_sample = i < reference_samples ? _reference_buffer[i] : 0;

            _work_buffer[work_buffer_offset++] = sample;  // Left mic.

            if (_enable_audio_processing) {
                _work_buffer[work_buffer_offset++] = reference_sample;  // Playback/reference channel.
            }

            if (work_buffer_offset * sizeof(int16_t) >= _work_buffer_len) {
                if (_enable_audio_processing) {
                    _dump.write_input(_work_buffer, work_buffer_offset / 2, _fed_frames);

                    _afe_handle->feed(_afe_data, _work_buffer);

                    _fed_frames += work_buffer_offset / 2;
                    _afe_fed.signal();
                } else {
                    _data_available.call({(uint8_t*)_work_buffer, _work_buffer_len});
                }

                work_buffer_offset = 0;
            }
        }

        xSemaphoreGive(_afe_lock);

        blanker->end_block((int64_t)mic_frames, true);

        if (clamped) {
            _mic_clamped += clamped;
        }
    }
}

// It fetches only the output the feeds have made. A fetch that waits for a feed that does not come,
// as at the end of a recording, makes the AFE warn of an empty ring at its time-out, and while it waits
// the task cannot recreate the AFE.
void I2SRecordingDevice::forward_task() {
    // From the AFE since it was created, against _fed_frames.
    uint32_t fetched_frames = 0;
    // What the AFE holds back: it has a fetch chunk ready once this much more has been fed. In esp-sr
    // 2.4.6 that is a feed chunk, for VC and FD alike (measured on the bench); a time-out raises it.
    uint32_t held_back_frames = _afe_handle->get_feed_chunksize(_afe_data);
    // Of the output made from before this recording, what this recording's fetches have dropped so far.
    uint32_t dropped_frames = 0;

    while (true) {
        _afe_fed.wait();

        if (_afe_request_pending) {
            recreate_afe();
            fetched_frames = 0;
            dropped_frames = 0;
            held_back_frames = _afe_handle->get_feed_chunksize(_afe_data);
        }

        const uint32_t fetch_frames = _afe_handle->get_fetch_chunksize(_afe_data);

        while (!_afe_request_pending && _fed_frames - fetched_frames >= fetch_frames + held_back_frames) {
            const uint32_t pending_frames = _fed_frames - fetched_frames;

            const auto res = _afe_handle->fetch_with_delay(_afe_data, FETCH_TIMEOUT);
            // The AFE held back more: from now on, the next feed has to come first.
            if (!res || res->ret_value != ESP_OK || res->data_size <= 0) {
                held_back_frames = pending_frames - fetch_frames + _afe_handle->get_feed_chunksize(_afe_data);
                ESP_LOGW(TAG, "The AFE held back its output with %" PRIu32 " frames fed; fetching from %" PRIu32,
                         pending_frames, fetch_frames + held_back_frames);
                break;
            }

            const size_t frames = res->data_size / sizeof(int16_t);
            _dump.write_output(res->data, frames, fetched_frames);

            // The output of the frames fed before this recording started, which comes the AFE's delay
            // later: the previous recording's tail, or what a new AFE gives before its first frame. Its
            // first frames are the recording's own.
            const auto stale = (int32_t)(_recording_start_frame + _afe_delay_frames - fetched_frames);
            const size_t drop = stale > 0 ? min((size_t)stale, frames) : 0;
            fetched_frames += frames;
            dropped_frames += drop;

            if (drop == frames) {
                continue;
            }
            if (dropped_frames) {
                ESP_LOGI(TAG, "Dropped the first %" PRIu32 " ms of the AFE's output, made from before this recording",
                         dropped_frames * 1000 / CONFIG_DEVICE_I2S_SAMPLE_RATE);
                dropped_frames = 0;
            }

            _data_available.call({(uint8_t*)(res->data + drop), (frames - drop) * sizeof(int16_t)});
        }
    }
}
