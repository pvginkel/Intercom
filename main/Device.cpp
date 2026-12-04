#include "support.h"

#include "Device.h"

#include <algorithm>

#include "NVSProperty.h"

LOG_TAG(Device);

static NVSPropertyI1 nvs_enabled("enabled");
static NVSPropertyF32 nvs_volume("volume");
static NVSPropertyF32 nvs_volume_scale_low("play_vol_low");
static NVSPropertyF32 nvs_volume_scale_high("play_vol_high");
static NVSPropertyI1 nvs_enable_audio_processing("en_audio_proc");
static NVSPropertyU32 nvs_audio_buffer_ms("audio_buf_ms");
static NVSPropertyU8 nvs_microphone_gain_bits("mic_gain_bits");
static NVSPropertyI1 nvs_recording_auto_volume_enabled("rec_autovol_en");
static NVSPropertyF32 nvs_recording_smoothing_factor("rec_smooth_fac");
static NVSPropertyI1 nvs_playback_auto_volume_enabled("play_autovol_en");
static NVSPropertyF32 nvs_playback_target_db("play_target_db");
static NVSPropertyF32 nvs_playback_notch_hz("play_notch_hz");
static NVSPropertyF32 nvs_playback_notch_db("play_notch_db");
static NVSPropertyF32 nvs_playback_notch_q("play_notch_q");

// The player's ring holds the lead (audio_buffer_ms), IntercomServer's lead over real time of about
// 500 ms, and 300 ms of jitter on top. At 16 kHz that is 32 KB at the default lead.
static constexpr uint32_t PLAYBACK_DEPTH_OVER_LEAD_MS = 800;
// How long a stream that ran dry plays silence while it waits for its next packet, before it ends and
// the output stops. A late packet within it costs its gap and the lead, not a restart (finding H3).
static constexpr uint32_t PLAYBACK_GRACE_MS = 500;
// What the output's DMA holds: 6 buffers of 240 frames, as the firmware played before it moved onto
// esp-audio-support. 30 ms would take 60 ms off the latency (finding L6, recommendation R7).
static constexpr uint32_t PLAYBACK_DMA_MS = 90;

#if CONFIG_DEVICE_I2S_BITS_PER_SAMPLE != 16
#error esp-audio-support plays 16-bit samples only
#endif

Device::Device(MQTTConnection& mqtt_connection, Controls& controls, Queue& queue)
    : _mqtt_connection(mqtt_connection), _controls(controls), _queue(queue) {
    _send_buffer = (uint8_t*)malloc(UDPReceiver::MAX_DATAGRAM);
}

void Device::begin(uint16_t udp_port) {
    load_state();

    _recording_device.on_data_available([this](auto data) { send_audio(data); });

    _recording_device.begin(_state.audio_config, _controls.get_button_edges());

    _recording_device.on_recording_changed([this](bool recording) {
        if (_state.recording != recording) {
            _state.recording = recording;

            _state_changed.call();
        }
    });

    begin_player(udp_port);

    _controls.on_red_led_active_changed([this](bool active) {
        _state.red_led = active;

        _state_changed.call();
    });
    _controls.on_green_led_active_changed([this](bool active) {
        _state.green_led = active;

        _state_changed.call();
    });

    _controls.on_press([this]() { send_action(DeviceAction::Click); });
    _controls.on_long_press([this]() { send_action(DeviceAction::LongClick); });

    _mqtt_connection.on_connected_changed([this](auto state) {
        if (state.connected) {
            _state_changed.call();
        }
    });
}

void Device::begin_player(uint16_t udp_port) {
    const auto& audio_config = _state.audio_config;

    // The ring in PSRAM: internal RAM goes to the AFE, Wi-Fi, TLS and the task stacks, and the output
    // reads the ring a block at a time.
    const AudioPlayerConfig config = {
        .i2s_port = I2S_NUM_0,
        .bclk_gpio = (gpio_num_t)BOARD_SPEAKER_SCK_PIN,
        .ws_gpio = (gpio_num_t)BOARD_SPEAKER_WS_PIN,
        .dout_gpio = (gpio_num_t)BOARD_SPEAKER_DATA_PIN,
        .format = I2SFormat::MSB,
        .dma_ms = PLAYBACK_DMA_MS,
        .sample_rate_hz = CONFIG_DEVICE_I2S_SAMPLE_RATE,
        .depth_ms = audio_config.audio_buffer_ms + PLAYBACK_DEPTH_OVER_LEAD_MS,
        .lead_ms = audio_config.audio_buffer_ms,
        .grace_ms = PLAYBACK_GRACE_MS,
        .buffer_in_psram = true,
        .volume = _state.volume,
        .min_db = audio_config.volume_scale_low,
        .max_db = audio_config.volume_scale_high,
        .auto_volume = audio_config.playback_auto_volume_enabled,
        .auto_volume_target_db = audio_config.playback_target_db,
        // On from the first sample.
        .notch_hz = audio_config.playback_notch_hz,
        .notch_db = audio_config.playback_notch_db,
        .notch_q = audio_config.playback_notch_q,
    };

    // The echo canceller's reference: each block as it is written, with the time its first sample plays.
    const I2SOutputTap tap = {
        .samples = [this](const int16_t* samples, size_t count,
                          int64_t time_us) { _recording_device.feed_reference_samples(samples, count, time_us); },
        .reset = [this]() { _recording_device.reset_feed_buffer(); },
    };

    ESP_ERROR_CHECK(_player.begin(config, tap));

    // On the output's task, which must not wait on MQTT: the state goes out from the app's.
    _player.on_playing_changed([this](bool) {
        if (!_queue.try_enqueue([this]() { update_playing(); })) {
            ESP_LOGW(TAG, "The app's queue is full; the playing state goes out with the next change");
        }
    });

    ESP_ERROR_CHECK(_player.listen(udp_port));
}

// On the app's task. It reads the player rather than what the change said, so a change it missed is
// caught up on with the next.
void Device::update_playing() {
    const auto playing = _player.is_playing();

    if (_state.playing != playing) {
        _state.playing = playing;

        _state_changed.call();
    }
}

void Device::send_action(DeviceAction action) {
    const auto data = action == DeviceAction::Click ? "click" : "long_click";

    ESP_LOGI(TAG, "Sending action '%s'", data);

    _mqtt_connection.send_trigger("set/action", data);
}

void Device::set_enabled(bool enabled) {
    if (_state.enabled != enabled) {
        _state.enabled = enabled;

        _state_changed.call();
        save_state();
    }
}

void Device::identify() {
    _controls.set_red_runner(new LedFadeRunner(0, 5000, 300));
    _controls.set_green_runner(new LedFadeRunner(1, 5000, 300));
}

void Device::set_volume(float volume) {
    _player.set_volume(volume);

    // The player clamps it to 0 to 1.
    volume = _player.get_volume();

    ESP_LOGI(TAG, "Volume %.2f, %.1f dB", volume, _player.get_volume_db());

    if (_state.volume != volume) {
        _state.volume = volume;

        _state_changed.call();
        save_state();
    }
}

void Device::set_recording(bool recording) {
    if (recording) {
        // Reset the packet index to prevent wrap around.
        _next_packet_index = 0;

        _recording_device.start();
    } else {
        _recording_device.stop();
    }
}

void Device::set_red_led(LedAction* action) { _controls.set_red_led(action); }

void Device::set_green_led(LedAction* action) { _controls.set_green_led(action); }

void Device::add_endpoint(const string& endpoint) {
    auto lock = _endpoints_lock.take();

    auto it = find_if(_remote_endpoints.begin(), _remote_endpoints.end(),
                      [&endpoint](const Endpoint& ep) { return ep.endpoint == endpoint; });

    if (it == _remote_endpoints.end()) {
        Endpoint ep = {
            .endpoint = endpoint,
        };

        ESP_ERROR_CHECK(parse_endpoint(&ep.addr, endpoint.c_str()));

        _remote_endpoints.push_back(ep);
    }
}

void Device::remove_endpoint(const string& endpoint) {
    auto lock = _endpoints_lock.take();

    auto it = find_if(_remote_endpoints.begin(), _remote_endpoints.end(),
                      [&endpoint](const Endpoint& ep) { return ep.endpoint == endpoint; });

    if (it != _remote_endpoints.end()) {
        _remote_endpoints.erase(it);
    }
}

vector<string> Device::get_endpoints() {
    auto lock = _endpoints_lock.take();

    vector<string> result;
    for (const auto& endpoint : _remote_endpoints) {
        result.push_back(endpoint.endpoint);
    }
    return result;
}

// Saves it, and applies at once what the recording device takes while recording (audio plan W5.1) and
// the player's notch (W11.3), so a change of only those keeps the echo canceller as it has converged.
// The others are the player's, set at its begin(), and the AFE input's, so a change of any of them
// restarts the device, as every change did before.
void Device::set_audio_configuration(const AudioConfiguration& config) {
    auto without_restart = _state.audio_config;
    without_restart.microphone_gain_bits = config.microphone_gain_bits;
    without_restart.recording_auto_volume_enabled = config.recording_auto_volume_enabled;
    without_restart.recording_smoothing_factor = config.recording_smoothing_factor;
    without_restart.playback_notch_hz = config.playback_notch_hz;
    without_restart.playback_notch_db = config.playback_notch_db;
    without_restart.playback_notch_q = config.playback_notch_q;

    const auto restart = !(config == without_restart);

    _state.audio_config = config;

    save_state();

    if (restart) {
        ESP_LOGI(TAG, "Audio configuration changed; restarting device");

        esp_restart();
    }

    ESP_LOGI(TAG, "Audio configuration changed; applied without a restart");

    _recording_device.apply_audio_configuration(config);
    // Application::parse_audio_configuration() refuses a notch the player would.
    _player.set_notch(config.playback_notch_hz, config.playback_notch_db, config.playback_notch_q);

    _state_changed.call();
}

cJSON* Device::get_state() {
    auto root = cJSON_CreateObject();

    cJSON_AddBoolToObject(root, "enabled", _state.enabled);
    cJSON_AddBoolToObject(root, "red_led", _state.red_led);
    cJSON_AddBoolToObject(root, "green_led", _state.green_led);
    cJSON_AddBoolToObject(root, "playing", _state.playing);
    cJSON_AddBoolToObject(root, "recording", _state.recording);
    cJSON_AddNumberToObject(root, "volume", _state.volume);

    const auto audio_config = cJSON_AddObjectToObject(root, "audio_config");
    cJSON_AddNumberToObject(audio_config, "volume_scale_low", _state.audio_config.volume_scale_low);
    cJSON_AddNumberToObject(audio_config, "volume_scale_high", _state.audio_config.volume_scale_high);
    cJSON_AddBoolToObject(audio_config, "enable_audio_processing", _state.audio_config.enable_audio_processing);
    cJSON_AddNumberToObject(audio_config, "audio_buffer_ms", _state.audio_config.audio_buffer_ms);
    cJSON_AddNumberToObject(audio_config, "microphone_gain_bits", _state.audio_config.microphone_gain_bits);
    cJSON_AddBoolToObject(audio_config, "recording_auto_volume_enabled",
                          _state.audio_config.recording_auto_volume_enabled);
    cJSON_AddNumberToObject(audio_config, "recording_smoothing_factor", _state.audio_config.recording_smoothing_factor);
    cJSON_AddBoolToObject(audio_config, "playback_auto_volume_enabled",
                          _state.audio_config.playback_auto_volume_enabled);
    cJSON_AddNumberToObject(audio_config, "playback_target_db", _state.audio_config.playback_target_db);
    cJSON_AddNumberToObject(audio_config, "playback_notch_hz", _state.audio_config.playback_notch_hz);
    cJSON_AddNumberToObject(audio_config, "playback_notch_db", _state.audio_config.playback_notch_db);
    cJSON_AddNumberToObject(audio_config, "playback_notch_q", _state.audio_config.playback_notch_q);

    // What the player has counted since boot (finding O7). The state goes out on each change, so the
    // counters are as of the last one, such as the end of a stream.
    const auto stats = _player.get_stats();
    const auto audio_stats = cJSON_AddObjectToObject(root, "audio_stats");
    cJSON_AddNumberToObject(audio_stats, "packets", stats.stream.packets);
    cJSON_AddNumberToObject(audio_stats, "gaps_filled", stats.stream.gaps_filled);
    cJSON_AddNumberToObject(audio_stats, "reordered", stats.stream.reordered);
    cJSON_AddNumberToObject(audio_stats, "late_or_duplicate", stats.stream.late_or_duplicate);
    cJSON_AddNumberToObject(audio_stats, "overflows", stats.stream.overflows);
    cJSON_AddNumberToObject(audio_stats, "invalid", stats.stream.invalid);
    cJSON_AddNumberToObject(audio_stats, "new_streams", stats.stream.new_streams);
    cJSON_AddNumberToObject(audio_stats, "underruns", stats.stream.underruns);
    cJSON_AddNumberToObject(audio_stats, "buffered_ms",
                            (double)stats.buffered_samples * 1000 / CONFIG_DEVICE_I2S_SAMPLE_RATE);
    cJSON_AddNumberToObject(audio_stats, "output_starts", stats.output.starts);
    cJSON_AddNumberToObject(audio_stats, "output_underruns", stats.output.underruns);
    cJSON_AddNumberToObject(audio_stats, "datagrams_received", stats.receiver.datagrams);
    cJSON_AddNumberToObject(audio_stats, "receive_errors", stats.receiver.errors);
    cJSON_AddNumberToObject(audio_stats, "datagrams_sent", stats.receiver.sent);
    cJSON_AddNumberToObject(audio_stats, "send_errors", stats.receiver.send_errors);

    const auto recording_stats = _recording_device.get_stats();
    cJSON_AddNumberToObject(audio_stats, "mic_clamped", recording_stats.mic_clamped);
    cJSON_AddNumberToObject(audio_stats, "mic_rx_overflows", recording_stats.mic_rx_overflows);
    cJSON_AddNumberToObject(audio_stats, "dump_sent", recording_stats.dump_sent);
    cJSON_AddNumberToObject(audio_stats, "dump_dropped", recording_stats.dump_dropped);

    return root;
}

void Device::load_state() {
    nvs_handle_t handle;
    ESP_ERROR_CHECK(nvs_open("storage", NVS_READWRITE, &handle));

    _state.enabled = nvs_enabled.get(handle, true);
    _state.volume = nvs_volume.get(handle, 0.8);

    // The top of the volume range is what 0.7 played on the old -30..-8 dB range: louder, the case's
    // nonlinearity leaves an echo the canceller cannot remove (docs/audio-quality-plan.md, W11).
    _state.audio_config.volume_scale_low = nvs_volume_scale_low.get(handle, -30);
    _state.audio_config.volume_scale_high = nvs_volume_scale_high.get(handle, -14.6);
    _state.audio_config.enable_audio_processing = nvs_enable_audio_processing.get(handle, true);
    _state.audio_config.audio_buffer_ms = nvs_audio_buffer_ms.get(handle, 200);
    _state.audio_config.microphone_gain_bits = nvs_microphone_gain_bits.get(handle, 3);
    _state.audio_config.recording_auto_volume_enabled = nvs_recording_auto_volume_enabled.get(handle, false);
    _state.audio_config.recording_smoothing_factor = nvs_recording_smoothing_factor.get(handle, 0.1);
    _state.audio_config.playback_auto_volume_enabled = nvs_playback_auto_volume_enabled.get(handle, true);
    _state.audio_config.playback_target_db = nvs_playback_target_db.get(handle, -14);
    // A cut at the bench case's resonance at 225 Hz, which ChatGPT's voice drove into a rattle the
    // echo canceller could not remove (docs/audio-quality-plan.md, W11.3). A configuration saved
    // before the notch has none of these, and takes them.
    _state.audio_config.playback_notch_hz = nvs_playback_notch_hz.get(handle, 223);
    _state.audio_config.playback_notch_db = nvs_playback_notch_db.get(handle, -10);
    _state.audio_config.playback_notch_q = nvs_playback_notch_q.get(handle, 6);

    nvs_close(handle);

    ESP_LOGI(TAG, "Loaded audio configuration:");
    ESP_LOGI(TAG, "  Volume scale low: %f", _state.audio_config.volume_scale_low);
    ESP_LOGI(TAG, "  Volume scale high: %f", _state.audio_config.volume_scale_high);
    ESP_LOGI(TAG, "  Enable audio processing: %s", _state.audio_config.enable_audio_processing ? "true" : "false");
    ESP_LOGI(TAG, "  Audio buffer (ms): %" PRIu32, _state.audio_config.audio_buffer_ms);
    ESP_LOGI(TAG, "  Microphone gain (bits): %d", _state.audio_config.microphone_gain_bits);
    ESP_LOGI(TAG, "  Recording auto volume enabled: %s",
             _state.audio_config.recording_auto_volume_enabled ? "true" : "false");
    ESP_LOGI(TAG, "  Recording smoothing factor: %f", _state.audio_config.recording_smoothing_factor);
    ESP_LOGI(TAG, "  Playback auto volume enabled: %s",
             _state.audio_config.playback_auto_volume_enabled ? "true" : "false");
    ESP_LOGI(TAG, "  Playback target Db: %f", _state.audio_config.playback_target_db);
    ESP_LOGI(TAG, "  Playback notch: %f Hz, %f dB, Q %f", _state.audio_config.playback_notch_hz,
             _state.audio_config.playback_notch_db, _state.audio_config.playback_notch_q);
}

void Device::save_state() {
    nvs_handle_t handle;
    ESP_ERROR_CHECK(nvs_open("storage", NVS_READWRITE, &handle));

    nvs_enabled.set(handle, _state.enabled);
    nvs_volume.set(handle, _state.volume);

    nvs_volume_scale_low.set(handle, _state.audio_config.volume_scale_low);
    nvs_volume_scale_high.set(handle, _state.audio_config.volume_scale_high);
    nvs_enable_audio_processing.set(handle, _state.audio_config.enable_audio_processing);
    nvs_audio_buffer_ms.set(handle, _state.audio_config.audio_buffer_ms);
    nvs_microphone_gain_bits.set(handle, _state.audio_config.microphone_gain_bits);
    nvs_recording_auto_volume_enabled.set(handle, _state.audio_config.recording_auto_volume_enabled);
    nvs_recording_smoothing_factor.set(handle, _state.audio_config.recording_smoothing_factor);
    nvs_playback_auto_volume_enabled.set(handle, _state.audio_config.playback_auto_volume_enabled);
    nvs_playback_target_db.set(handle, _state.audio_config.playback_target_db);
    nvs_playback_notch_hz.set(handle, _state.audio_config.playback_notch_hz);
    nvs_playback_notch_db.set(handle, _state.audio_config.playback_notch_db);
    nvs_playback_notch_q.set(handle, _state.audio_config.playback_notch_q);

    nvs_close(handle);
}

// From the player's port: IntercomServer takes the microphone only from the endpoint the device
// advertises.
void Device::send_audio(Span<uint8_t> data) {
    const size_t chunk_len = UDPReceiver::MAX_DATAGRAM - StreamBuffer::HEADER_BYTES;

    for (size_t offset = 0; offset < data.len(); offset += chunk_len) {
        auto packet_index = _next_packet_index++;
        *(uint32_t*)_send_buffer = htonl((uint32_t)packet_index);

        auto this_chunk_len = min(chunk_len, data.len() - offset);

        memcpy(_send_buffer + StreamBuffer::HEADER_BYTES, data.buffer() + offset, this_chunk_len);

        auto lock = _endpoints_lock.take();

        for (const auto& endpoint : _remote_endpoints) {
            _player.send(endpoint.addr, _send_buffer, this_chunk_len + StreamBuffer::HEADER_BYTES);
        }
    }
}
