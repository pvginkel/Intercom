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
// While the button is down in a recording, the read task holds back this many of the blocks it read,
// 128 ms, before it processes them. A release clicks before its contact opens too, 11 to 59 ms before
// the edge the interrupt sees (ClickBlanker). With the blocks held back, the frames of at least the
// last 128 ms before the edge are still unprocessed when the read task reads it, as long as the task
// keeps up, and the click blanker can look for that pre-click in them and blank it before they go to
// the AFE. The stream is that much later while the button is down.
static constexpr size_t HOLD_BLOCKS = 4;
// Once the button is up, the read task processes up to this many of the blocks it holds per block it
// reads, one more than it reads, so it catches up over as many reads as it held blocks, and the
// channel's queue fills by no more than a block's processing a read meanwhile.
static constexpr size_t CATCH_UP_BLOCKS = 2;
// After a recording stops, the read task feeds the AFE this many more blocks, 256 ms, of silence, the
// microphone and the reference both, and the fetch's task drops what they make. Between recordings the
// AFE is not fed, and its output carries what it was fed last some 25 to 90 ms into what it makes of
// the next recording's first frames: on the bench, when the far end still played as a recording
// stopped, the next stream opened with a burst of up to -17 dBFS. The live microphone will not do for
// the flush: with the reference silent the AFE cannot cancel the far end in it, and passed it on at
// -3 dBFS. The canceller's filter is some 128 ms long, and the output lags the input up to 70 ms.
static constexpr uint32_t FLUSH_BLOCKS = 8;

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

// A block of the microphone as read, before the gain, and its first frame on the read task's time base.
struct I2SRecordingDevice::MicBlock {
    int32_t* samples;
    size_t frames;
    uint64_t start;

    uint64_t end() const { return start + frames; }
};

// The pre-AFE gain, read once per block: an MQTT audio_config and the console may change it while
// recording (apply_audio_configuration()).
struct I2SRecordingDevice::MicGain {
    uint8_t bits;
    bool auto_volume;
    float smoothing_factor;

    explicit MicGain(const I2SRecordingDevice& device)
        // The shift in gain_sample() is undefined past 16 bits, and an MQTT audio_config may set any.
        : bits(min<uint8_t>(device._microphone_gain_bits, 16)),
          auto_volume(device._auto_volume_enabled),
          smoothing_factor(device._smoothing_factor) {}
};

// What the read task keeps of a recording, which its first block resets.
struct I2SRecordingDevice::RecordingState {
    // The recording's first block has yet to go to the AFE.
    bool start_pending;
    size_t work_buffer_offset;
    float smoothed_peak;
    uint32_t afe_generation;
    bool feed_buffer_synced;
    // For the line at its end: the blocks processed as they came in or caught up with, how long that
    // took, and the channel's overflows at its start.
    uint32_t processed_blocks;
    int64_t processing_us;
    int64_t longest_processing_us;
    uint32_t overflows_at_start;
};

// The blocks the read task has read and not processed yet, oldest first, in a ring of slots it allocates
// once: while the button is down in a recording, up to HOLD_BLOCKS of them, and between recordings none.
// The read task reads each block into the slot after them.
class I2SRecordingDevice::HeldBlocks final : public HeldFrames {
    // The blocks held back and the one just read.
    static constexpr size_t SLOTS = HOLD_BLOCKS + 1;

    const I2SRecordingDevice& _device;
    const RecordingState& _recording;
    MicBlock _slots[SLOTS]{};
    size_t _first{};
    size_t _count{};

public:
    // `recording` is where processing has the auto-volume's smoothing, which read() goes on from.
    HeldBlocks(const I2SRecordingDevice& device, const RecordingState& recording, size_t block_frames)
        : _device(device), _recording(recording) {
        // In internal RAM, as the task's other buffers.
        const auto samples = (int32_t*)heap_caps_malloc(SLOTS * block_frames * sizeof(int32_t), MALLOC_CAP_INTERNAL);
        ESP_ERROR_ASSERT(samples);

        for (size_t i = 0; i < SLOTS; i++) {
            _slots[i].samples = samples + i * block_frames;
        }
    }
    HeldBlocks(const HeldBlocks&) = delete;
    HeldBlocks& operator=(const HeldBlocks&) = delete;
    ~HeldBlocks() { heap_caps_free(_slots[0].samples); }

    size_t count() const { return _count; }
    // The slot to read the next block into: there is one while it holds fewer than SLOTS.
    MicBlock& next() { return _slots[(_first + _count) % SLOTS]; }
    // Holds the block read into next().
    void push() { _count++; }
    MicBlock& front() { return _slots[_first]; }
    void pop() {
        _first = (_first + 1) % SLOTS;
        _count--;
    }

    // While it holds a block.
    int64_t first() const override { return (int64_t)_slots[_first].start; }

    void read(int64_t from, int64_t to, int16_t* out, int64_t& start, int64_t& end) const override {
        // The auto-volume's smoothing goes on from where processing has it, over every frame in order,
        // as processing will.
        auto smoothed_peak = _recording.smoothed_peak;
        uint32_t clamped = 0;
        int64_t run_start = from;
        int64_t run_end = from;

        for (size_t i = 0; i < _count; i++) {
            const auto& block = _slots[(_first + i) % SLOTS];
            const auto block_start = (int64_t)block.start;
            if (block_start >= to) {
                break;
            }

            // A gap, where the driver dropped frames: the run of frames starts over.
            if (i == 0 || block_start != run_end) {
                run_start = block_start;
            }
            run_end = (int64_t)block.end();

            const MicGain gain(_device);
            for (size_t j = 0; j < block.frames; j++) {
                const auto frame = block_start + (int64_t)j;
                if (frame >= to) {
                    break;
                }

                const auto sample = gain_sample(block.samples[j], gain, smoothed_peak, clamped);
                if (frame >= from) {
                    out[frame - from] = sample;
                }
            }
        }

        start = max(from, run_start);
        end = max(start, min(to, run_end));
    }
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

    // We keep the sample buffer equal to the feed buffer to keep latency down. The read task allocates
    // its blocks.
    _read_buffer_len = feed_chunksize * 1 /* mono */ * sizeof(int32_t);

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
    // The queue takes what comes in while the read task catches up after a release, CATCH_UP_BLOCKS a
    // read: on the bench a block took up to 30 ms to process in the first recording after a boot, and
    // two of them a read for four reads add some 112 ms to the queue, past the default 6 buffers' 96.
    // 12 buffers of 256 frames, 192 ms, take 12 KB of internal RAM, 6 more.
    chan_config.dma_desc_num = 12;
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
    // A recording that ended before: the new AFE's output, the rest of a flush, is not its.
    _recording_end_frame = 0;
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

// A sample of the microphone as read, after the gain and the clamp, as processing gives it to the click
// blanker, and the pre-click's search sees it. `clamped` counts the samples the clamp clipped.
int16_t I2SRecordingDevice::gain_sample(int32_t raw, const MicGain& gain, float& smoothed_peak, uint32_t& clamped) {
    // The INMP441 writes bits 1 through 24. To align this with a 32 bit value,
    // the shift would have to be (source << 1) >> 8. We however need to compress
    // the value into 16 bits. This is done with a smoothing algorithm.
    // The value of _microphone_gain_bits determines how much
    // bits we actually give the method. The full 24 bit range is too much (it
    // picks up far to low volume audio), so we clip the bottom here already.
    //
    // The result will be 24 bits compressed into (16 + _microphone_gain_bits)
    // bits.

    const auto raw_sample = (raw << 1) >> (16 - gain.bits);
    const auto scaled_sample =
        gain.auto_volume ? scale_sample(raw_sample, gain.smoothing_factor, smoothed_peak) : raw_sample;
    const auto clamped_sample = (int16_t)clamp<int32_t>(scaled_sample, INT16_MIN, INT16_MAX);
    if (clamped_sample != scaled_sample) {
        clamped++;
    }

    return clamped_sample;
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
// what it reads. start() and stop() only flip _recording. While the button is down in a recording it
// holds back the last HOLD_BLOCKS blocks it read, and processes the oldest as a new one comes in; once
// the button is up it catches up, CATCH_UP_BLOCKS a read, and when the recording stops it processes all
// it holds.
void I2SRecordingDevice::read_task() {
    // The frames the channel has received since begin() enabled it, through the block just read, with
    // those the driver dropped: the time base the reference lines up against at each start. It runs on
    // from boot, so it holds only while the I2S clock and esp_timer share the crystal.
    uint64_t mic_frames = 0;
    // The overflows mic_frames has counted. The channel did not run before begin() enabled it.
    uint32_t counted_overflows = 0;

    auto recording = false;
    RecordingState state{};
    // The blocks of the AFE's flush still to feed, after the recording stopped (FLUSH_BLOCKS).
    uint32_t flush_blocks = 0;
    // On the heap: its history and its search would take a good part of the stack the AFE's feed needs.
    const auto blanker = make_unique<ClickBlanker>(*_button_edges, _mic_start_time);
    const auto held = make_unique<HeldBlocks>(*this, state, _read_buffer_len / sizeof(int32_t));

    while (true) {
        auto& block = held->next();

        size_t read;
        ESP_ERROR_CHECK(i2s_channel_read(_chan, block.samples, _read_buffer_len, &read, portMAX_DELAY));
        const auto read_time = esp_timer_get_time();

        // Each overflow dropped a DMA buffer of the queue, which is read in order: most likely while
        // the task was busy with the previous block, so it is counted before this one.
        const uint32_t overflows = _mic_rx_overflows;
        mic_frames += (uint64_t)(overflows - counted_overflows) * _dma_frame_num;
        counted_overflows = overflows;

        block.start = mic_frames;
        block.frames = read / sizeof(int32_t);
        mic_frames += block.frames;

        // Between recordings the block is dropped. The block whose read returned after start() or
        // stop() is the first one in or out.
        if (!_recording) {
            if (recording) {
                recording = false;

                // What it held back is the recording's, and goes to the AFE as it would have without.
                while (held->count()) {
                    process_block(state, *blanker, held->front());
                    held->pop();
                }

                // The recording's stream ends with what it fed; the flush's output is dropped.
                _recording_end_frame = _fed_frames.load();
                _recording_ended = true;
                flush_blocks = _enable_audio_processing ? FLUSH_BLOCKS : 0;

                blanker->stop();

                ESP_LOGI(TAG, "Recording stopped");

                // A block takes 32 ms to come in, and the channel's queue holds 192 ms (begin_i2s()): how
                // long processing took, and the overflows, the queue's buffers lost where it fell behind.
                ESP_LOGI(TAG,
                         "The read task processed %" PRIu32 " blocks as they came in or caught up, %" PRId64
                         " us a block on average and %" PRId64 " at the most; the microphone's queue overflowed %" PRIu32
                         " times",
                         state.processed_blocks,
                         state.processed_blocks ? state.processing_us / state.processed_blocks : 0,
                         state.longest_processing_us, overflows - state.overflows_at_start);
            }

            // The flush goes on from the recording's last frames, the chunk so far with it.
            if (flush_blocks) {
                process_block(state, *blanker, block, true);
                flush_blocks--;
            }
            // The chunk so far is not fed.
            if (!flush_blocks && state.work_buffer_offset) {
                _dump.skip_input(state.work_buffer_offset / 2);
                state.work_buffer_offset = 0;
            }

            continue;
        }

        held->push();

        if (!recording) {
            recording = true;

            // A flush the recording cut short: its chunk so far is not fed.
            if (flush_blocks) {
                flush_blocks = 0;
                _dump.skip_input(state.work_buffer_offset / 2);
            }

            state = {
                .start_pending = true,
                .work_buffer_offset = 0,
                .smoothed_peak = 1.0f,
                .afe_generation = 0,
                .feed_buffer_synced = false,
                .processed_blocks = 0,
                .processing_us = 0,
                .longest_processing_us = 0,
                .overflows_at_start = overflows,
            };

            // How long the block's last frame was in by the time its read returned. It takes at most a
            // DMA buffer and the task's latency. A trend over the hours means the I2S clock drifts
            // against esp_timer, and a step means frames lost that the overflows did not count.
            const auto lateness_us = read_time - (_mic_start_time + frames_to_us(mic_frames));

            ESP_LOGI(TAG,
                     "Recording starts at mic frame %" PRIu64 "; the block ended %" PRId64
                     " us before its read returned",
                     block.start, lateness_us);

            blanker->start((int64_t)block.start);
        }

        // Before the edges are read: the interrupt publishes a burst before it sets the level, so when
        // the button is up here, the release is among the edges read below.
        const bool hold = _button_edges->is_down();

        // Before any of the held blocks is processed, so that the windows of the edges that came in
        // since the last block cover them, and a release's pre-click is looked for in them.
        blanker->read_edges(*held, _click_blanking);

        // At most CATCH_UP_BLOCKS a read. A block takes some 20 ms to process, most of it the AFE's feed,
        // and up to 30, so all it held at once would take longer than the channel's default queue held:
        // on the bench it overflowed two or three buffers at each release, and the microphone and the
        // blanking in them were lost.
        for (size_t i = 0; i < CATCH_UP_BLOCKS && held->count() > (hold ? HOLD_BLOCKS : 0); i++) {
            const auto start = esp_timer_get_time();
            process_block(state, *blanker, held->front());
            held->pop();

            const auto took = esp_timer_get_time() - start;
            state.processed_blocks++;
            state.processing_us += took;
            state.longest_processing_us = max(state.longest_processing_us, took);
        }
    }
}

// A block of the recording, as read or after it was held back: the reference that lines up with it,
// the gain, the clamp and the blanking, and the AFE's feed, or the stream when the AFE is off. Or a
// block of the AFE's flush after it (`flush`): silence, of the microphone and the reference.
void I2SRecordingDevice::process_block(RecordingState& recording, ClickBlanker& blanker, const MicBlock& block,
                                       bool flush) {
    const auto samples = block.frames;
    size_t reference_read = 0;

    if (!flush) {
        auto guard = _lock.take();

        if (!recording.feed_buffer_synced) {
            // Sync the feed buffer with the recording offset. If the block's time lies within the
            // data buffered in the feed buffer, sync up the head of the feed buffer with the block's
            // time and take samples from it. The time is the block's own, on the time base: one that
            // was held back is processed up to 160 ms after its frames came in.
            const auto block_time = _mic_start_time + frames_to_us(block.start);

            auto feed_buffer_start_time =
                _feed_buffer_end_time - SAMPLES_TO_US(_feed_buffer.available() / sizeof(int16_t));

            if (block_time >= feed_buffer_start_time && block_time <= _feed_buffer_end_time) {
                // Sync up the head of the feed buffer with the block's time.
                const auto skip = US_TO_SAMPLES(block_time - feed_buffer_start_time) * sizeof(int16_t);

                _feed_buffer.skip(skip);

                recording.feed_buffer_synced = true;
            }
        }

        if (recording.feed_buffer_synced) {
            reference_read = _feed_buffer.read(_reference_buffer, samples * sizeof(int16_t));
            if (reference_read < samples * sizeof(int16_t)) {
                recording.feed_buffer_synced = false;
            }
        }
    }

    // While the fetch's task recreates the AFE, the block is dropped, with the chunk so far.
    if (xSemaphoreTake(_afe_lock, 0) != pdTRUE) {
        _dump.skip_input(recording.work_buffer_offset / 2 + samples);
        recording.work_buffer_offset = 0;
        if (!flush) {
            blanker.end_block((int64_t)block.start, (int64_t)block.end(), false);
        }
        return;
    }

    // The recording's first block the AFE takes. What the AFE still holds of the previous recording
    // is not sent (_recording_start_frame). Under the lock, so a recreate does not reset the count
    // in between, but without waiting for one, so the channel's queue does not overflow meanwhile.
    if (recording.start_pending) {
        recording.start_pending = false;
        _recording_start_frame = _fed_frames.load();
        // The output of the frames before it is dropped as the previous recording's (forward_task()).
        _recording_ended = false;
        recording.afe_generation = _afe_generation;
    }

    // A recreated AFE may take another chunk size: the chunk starts over.
    if (recording.afe_generation != _afe_generation) {
        recording.afe_generation = _afe_generation;
        _dump.skip_input(recording.work_buffer_offset / 2);
        recording.work_buffer_offset = 0;
    }

    const auto reference_samples = reference_read / sizeof(int16_t);
    const MicGain gain(*this);
    auto& work_buffer_offset = recording.work_buffer_offset;
    uint32_t clamped = 0;

    for (size_t i = 0; i < samples; i++) {
        // After the gain and the clamp, so that it measures what the AFE would have taken, and before
        // the AFE, so that the AGC never hears the button's click.
        const auto sample = flush ? (int16_t)0
                                  : blanker.process((int64_t)(block.start + i),
                                                    gain_sample(block.samples[i], gain, recording.smoothed_peak, clamped));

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

    if (!flush) {
        blanker.end_block((int64_t)block.start, (int64_t)block.end(), true);
    }

    if (clamped) {
        _mic_clamped += clamped;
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
            // And the output of the frames fed after the recording stopped, the AFE's flush.
            size_t end = frames;
            if (_recording_ended) {
                const auto left = (int32_t)(_recording_end_frame + _afe_delay_frames - fetched_frames);
                end = left > 0 ? min((size_t)left, frames) : 0;
            }
            fetched_frames += frames;
            dropped_frames += drop;

            if (drop >= end) {
                continue;
            }
            if (dropped_frames) {
                ESP_LOGI(TAG, "Dropped the first %" PRIu32 " ms of the AFE's output, made from before this recording",
                         dropped_frames * 1000 / CONFIG_DEVICE_I2S_SAMPLE_RATE);
                dropped_frames = 0;
            }

            _data_available.call({(uint8_t*)(res->data + drop), (end - drop) * sizeof(int16_t)});
        }
    }
}
