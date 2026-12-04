#include "support.h"

#include "Application.h"

#include "Messages.h"
#include "driver/i2c.h"

LOG_TAG(Application);

Application::Application()
    : _controls(&get_queue()), _device(get_mqtt_connection(), _controls, get_queue()), _console(get_queue()) {}

MQTTDeviceConfiguration Application::get_device_configuration() {
    auto config = ApplicationBase::get_device_configuration();
    config.model_id = strformat("%s v%d", config.model.c_str(), HARDWARE_VERSION);
    return config;
}

int8_t Application::get_wifi_max_tx_power() { return BOARD_WIFI_MAX_TX_POWER; }

void Application::do_begin() {
    // First, so that it answers during the rest of the boot. Its task does the work.
    _console.begin({
        .get_state = [this]() -> cJSON* { return _device_started ? _device.get_state() : nullptr; },
        .apply_audio_configuration =
            [this](const string& json) {
                ESP_LOGI(TAG, "Audio configuration from the console %s", json.c_str());

                apply_audio_configuration(json);
            },
        .is_device_started = [this]() { return _device_started; },
        .get_endpoints = [this]() { return _device.get_endpoints(); },
        .add_endpoint =
            [this](const string& endpoint) {
                ESP_LOGI(TAG, "Adding audio recipient endpoint %s from the console", endpoint.c_str());

                _device.add_endpoint(endpoint);
            },
        .remove_endpoint =
            [this](const string& endpoint) {
                ESP_LOGI(TAG, "Removing audio recipient endpoint %s from the console", endpoint.c_str());

                _device.remove_endpoint(endpoint);
            },
        .set_recording =
            [this](bool recording) {
                ESP_LOGI(TAG, "Setting recording to %s from the console", recording ? "true" : "false");

                _device.set_recording(recording);
            },
        .is_recording = [this]() { return _device.is_recording(); },
        .set_volume =
            [this](float volume) {
                ESP_LOGI(TAG, "Setting volume to %.2f from the console", volume);

                _device.set_volume(volume);
                return _device.get_volume();
            },
        .get_volume = [this]() { return _device.get_volume(); },
        .set_notch =
            [this](float frequency_hz, float gain_db, float q) {
                ESP_LOGI(TAG, "Setting the notch from the console, until the next boot or audio_config");

                return _device.get_player().set_notch(frequency_hz, gain_db, q);
            },
        .get_notch = [this](float& frequency_hz, float& gain_db,
                            float& q) { _device.get_player().get_notch(frequency_hz, gain_db, q); },
        .set_dump_target = [this](const sockaddr_in* target) -> esp_err_t {
            if (!target) {
                _device.stop_dump();
                return ESP_OK;
            }
            return _device.start_dump(*target);
        },
        .get_dump_target =
            [this](sockaddr_in& target) {
                if (!_device.is_dumping()) {
                    return false;
                }
                target = _device.get_dump_target();
                return true;
            },
        .get_afe_settings =
            [this](AfeSettings& settings, uint8_t& microphone_gain_bits) {
                auto& recording_device = _device.get_recording_device();
                if (!recording_device.is_begun()) {
                    return ESP_ERR_INVALID_STATE;
                }
                settings = recording_device.get_afe_settings();
                microphone_gain_bits = recording_device.get_microphone_gain_bits();
                return ESP_OK;
            },
        .set_afe_settings =
            [this](const AfeSettings& settings) {
                ESP_LOGI(TAG, "Recreating the AFE from the console");

                return _device.get_recording_device().set_afe_settings(settings);
            },
        .set_microphone_gain_bits =
            [this](uint8_t bits) {
                ESP_LOGI(TAG, "Setting the microphone gain to %d bits from the console, until the next boot", bits);

                _device.get_recording_device().set_microphone_gain_bits(bits);
            },
        .set_click_blanking =
            [this](bool on) {
                ESP_LOGI(TAG, "Turning the click blanker %s from the console, until the next boot", on ? "on" : "off");

                _device.get_recording_device().set_click_blanking(on);
            },
        .is_click_blanking = [this]() { return _device.get_recording_device().is_click_blanking(); },
        .simulate_button =
            [this](bool down) {
                ESP_LOGI(TAG, "Simulating the button going %s from the console", down ? "down" : "up");

                _controls.get_button_edges().simulate(down);
            },
    });

    _controls.begin();

    _controls.set_red_runner(new LedFadeRunner(0, 0, 500));

    get_mqtt_connection().on_publish_discovery([this]() { register_mqtt_callbacks(); });

    get_mqtt_connection().on_connected_changed([this](auto state) {
        if (state.connected) {
            state_changed();
        }
    });

    get_mqtt_connection().on_create_configuration([this](cJSON* json) {
        auto audio_formats = cJSON_AddObjectToObject(json, "audio_formats");

        auto audio_formats_in = cJSON_AddObjectToObject(audio_formats, "in");
        cJSON_AddStringToObject(audio_formats_in, "channel_layout", "mono");
        cJSON_AddNumberToObject(audio_formats_in, "sample_rate", CONFIG_DEVICE_I2S_SAMPLE_RATE);
        cJSON_AddNumberToObject(audio_formats_in, "bit_rate", CONFIG_DEVICE_I2S_BITS_PER_SAMPLE);

        auto audio_formats_out = cJSON_AddObjectToObject(audio_formats, "out");
        cJSON_AddStringToObject(audio_formats_out, "channel_layout", "mono");
        cJSON_AddNumberToObject(audio_formats_out, "sample_rate", CONFIG_DEVICE_I2S_SAMPLE_RATE);
        cJSON_AddNumberToObject(audio_formats_out, "bit_rate", CONFIG_DEVICE_I2S_BITS_PER_SAMPLE);

        cJSON_AddStringToObject(json, "endpoint",
                                strformat("%s:%d", get_network_connection().get_ip_address(), UDP_PORT).c_str());

        // Every intercom has both: "intercom" covers calls, ChatGPT conversations and the pick-up
        // button; "pa" covers the doorbell and other broadcasts.
        auto capabilities = cJSON_AddArrayToObject(json, "capabilities");
        cJSON_AddItemToArray(capabilities, cJSON_CreateString("intercom"));
        cJSON_AddItemToArray(capabilities, cJSON_CreateString("pa"));
    });
}

void Application::register_mqtt_callbacks() {
    get_mqtt_connection().publish_button_discovery(
        {
            .name = "Identify",
            .object_id = "identify",
            .entity_category = "config",
            .device_class = "identify",
        },
        [this]() {
            ESP_LOGI(TAG, "Requested identification");

            _device.identify();
        });

    get_mqtt_connection().publish_button_discovery(
        {
            .name = "Restart",
            .object_id = "restart",
            .entity_category = "config",
            .device_class = "restart",
        },
        []() {
            ESP_LOGI(TAG, "Requested restart");

            esp_restart();
        });

    get_mqtt_connection().publish_number_discovery(
        MQTTDiscovery{
            .name = "Volume",
            .object_id = "volume",
            .icon = "mdi:knob",
            .entity_category = "config",
            .device_class = "sound_pressure",
        },
        MQTTNumberDiscovery{
            .unit_of_measurement = "Db",
            .value_template = "{{ value_json.volume }}",
            .min = 0,
            .max = 1,
            .step = 0.1,
        },
        [this](const std::string& value) {
            ESP_LOGI(TAG, "Setting volume to %s", value.c_str());

            cJSON_Data root = {cJSON_Parse(value.c_str())};

            if (cJSON_IsNumber(*root)) {
                _device.set_volume((*root)->valuedouble);
            } else {
                ESP_LOGE(TAG, "Failed to parse value '%s' as float", value.c_str());
            }
        });

    get_mqtt_connection().publish_binary_sensor_discovery(
        MQTTDiscovery{
            .name = "Playing",
            .object_id = "playing",
            .icon = "mdi:play",
            .entity_category = "diagnostic",
        },
        MQTTBinarySensorDiscovery{
            .value_template = "{{ value_json.playing }}",
        });

    get_mqtt_connection().publish_binary_sensor_discovery(
        MQTTDiscovery{
            .name = "Recording",
            .object_id = "recording",
            .icon = "mdi:record",
            .entity_category = "diagnostic",
        },
        MQTTBinarySensorDiscovery{
            .value_template = "{{ value_json.recording }}",
        });

    get_mqtt_connection().publish_switch_discovery(
        MQTTDiscovery{
            .name = "Enabled",
            .object_id = "enabled",
            .icon = "mdi:toggle-switch",
            .entity_category = "config",
        },
        MQTTSwitchDiscovery{
            .value_template = "{{ value_json.enabled }}",
        },
        [this](bool enabled) {
            ESP_LOGI(TAG, "Setting enabled to %s", enabled ? "true" : "false");

            _device.set_enabled(enabled);
        });

    get_mqtt_connection().register_callback("recording", [this](const string& value) {
        ESP_LOGI(TAG, "Setting recording to %s", value.c_str());

        _device.set_recording(iequals(value, "true"));
    });

    get_mqtt_connection().register_callback("red_led", [this](const string& value) {
        ESP_LOGI(TAG, "Setting red led to %s", value.c_str());

        if (auto action = parse_led_action(value)) {
            _device.set_red_led(action);
        }
    });

    get_mqtt_connection().register_callback("green_led", [this](const string& value) {
        ESP_LOGI(TAG, "Setting green led to %s", value.c_str());

        if (auto action = parse_led_action(value)) {
            _device.set_green_led(action);
        }
    });

    get_mqtt_connection().register_callback("add_endpoint", [this](const string& value) {
        ESP_LOGI(TAG, "Adding audio recipient endpoint %s", value.c_str());

        _device.add_endpoint(value);
    });

    get_mqtt_connection().register_callback("remove_endpoint", [this](const string& value) {
        ESP_LOGI(TAG, "Removing audio recipient endpoint %s", value.c_str());

        _device.remove_endpoint(value);
    });

    get_mqtt_connection().register_callback("audio_config", [this](const string& value) {
        ESP_LOGI(TAG, "Received audio configuration %s", value.c_str());

        apply_audio_configuration(value);
    });
}

void Application::do_network_available() {
    _device.on_state_changed([this]() { state_changed(); });
    _device.begin(UDP_PORT);
    _device_started = true;
}

void Application::do_ready() {
    // Enable the buttons.
    _controls.set_enabled(true);
    _controls.set_red_runner(new LedOffRunner());
}

void Application::do_process() { _controls.update(); }

void Application::state_changed() {
    if (!get_mqtt_connection().is_connected()) {
        return;
    }

    // send_state() borrows the object; it is ours to free.
    auto state = _device.get_state();
    get_mqtt_connection().send_state(state);
    cJSON_Delete(state);
}

// From MQTT and from the console. The device saves the configuration, and restarts unless only the settings
// it applies at once changed (Device::set_audio_configuration()). The parse starts from the unit's own
// configuration, so a field a document may omit keeps its value.
void Application::apply_audio_configuration(const string& json) {
    auto config = _device.get_audio_configuration();
    if (parse_audio_configuration(json, config)) {
        _device.set_audio_configuration(config);
    } else {
        ESP_LOGE(TAG, "Failed to parse audio configuration");
    }
}

// Every field is required but the notch's: IntercomServer's test bed does not send them yet, and an
// omitted one keeps what `config` holds. A notch the player would refuse refuses the document.
bool Application::parse_audio_configuration(const string& json, AudioConfiguration& config) {
    cJSON_Data root = {cJSON_Parse(json.c_str())};
    if (!*root) {
        return false;
    }

    auto item = cJSON_GetObjectItem(*root, "volume_scale_low");
    if (!cJSON_IsNumber(item)) {
        return false;
    }
    config.volume_scale_low = (float)item->valuedouble;

    item = cJSON_GetObjectItem(*root, "volume_scale_high");
    if (!cJSON_IsNumber(item)) {
        return false;
    }
    config.volume_scale_high = (float)item->valuedouble;

    item = cJSON_GetObjectItem(*root, "enable_audio_processing");
    if (!cJSON_IsBool(item)) {
        return false;
    }
    config.enable_audio_processing = cJSON_IsTrue(item);

    item = cJSON_GetObjectItem(*root, "audio_buffer_ms");
    if (!cJSON_IsNumber(item)) {
        return false;
    }
    config.audio_buffer_ms = (uint32_t)item->valueint;

    item = cJSON_GetObjectItem(*root, "microphone_gain_bits");
    if (!cJSON_IsNumber(item)) {
        return false;
    }
    config.microphone_gain_bits = (uint8_t)item->valueint;

    item = cJSON_GetObjectItem(*root, "recording_auto_volume_enabled");
    if (!cJSON_IsBool(item)) {
        return false;
    }
    config.recording_auto_volume_enabled = cJSON_IsTrue(item);

    item = cJSON_GetObjectItem(*root, "recording_smoothing_factor");
    if (!cJSON_IsNumber(item)) {
        return false;
    }
    config.recording_smoothing_factor = (float)item->valuedouble;

    item = cJSON_GetObjectItem(*root, "playback_auto_volume_enabled");
    if (!cJSON_IsBool(item)) {
        return false;
    }
    config.playback_auto_volume_enabled = cJSON_IsTrue(item);

    item = cJSON_GetObjectItem(*root, "playback_target_db");
    if (!cJSON_IsNumber(item)) {
        return false;
    }
    config.playback_target_db = (float)item->valuedouble;

    for (const auto& [name, value] : {
             pair{"playback_notch_hz", &config.playback_notch_hz},
             pair{"playback_notch_db", &config.playback_notch_db},
             pair{"playback_notch_q", &config.playback_notch_q},
         }) {
        item = cJSON_GetObjectItem(*root, name);
        if (item) {
            if (!cJSON_IsNumber(item)) {
                return false;
            }
            *value = (float)item->valuedouble;
        }
    }

    // As PeakingFilter::set() takes it: 0 dB is off, whatever the frequency and Q.
    const auto nyquist_hz = CONFIG_DEVICE_I2S_SAMPLE_RATE / 2.0f;
    if (config.playback_notch_db != 0 && (!isfinite(config.playback_notch_db) || !(config.playback_notch_hz > 0) ||
                                          !(config.playback_notch_hz < nyquist_hz) || !(config.playback_notch_q > 0) ||
                                          !isfinite(config.playback_notch_q))) {
        ESP_LOGE(TAG, "The notch at %f Hz, %f dB, Q %f needs a frequency between 0 and %.0f Hz and a Q above 0",
                 config.playback_notch_hz, config.playback_notch_db, config.playback_notch_q, nyquist_hz);
        return false;
    }

    return true;
}

LedAction* Application::parse_led_action(const string& data) {
    LedState state;
    int duration = -1;
    int on = -1;
    int off = -1;

    cJSON_Data root = {cJSON_Parse(data.c_str())};
    if (!*root) {
        ESP_LOGE(TAG, "Failed to parse led action JSON");
        return nullptr;
    }

    auto state_item = cJSON_GetObjectItemCaseSensitive(*root, "state");
    if (cJSON_IsString(state_item) && state_item->valuestring) {
        string state_str(state_item->valuestring);
        if (state_str == "on") {
            state = LedState::On;
        } else if (state_str == "off") {
            state = LedState::Off;
        } else if (state_str == "blink") {
            state = LedState::Blink;
        } else {
            ESP_LOGE(TAG, "Unknown led state %s", state_str.c_str());
            return nullptr;
        }
    } else {
        ESP_LOGE(TAG, "Missing led state");
        return nullptr;
    }

    auto duration_item = cJSON_GetObjectItemCaseSensitive(*root, "duration");
    if (cJSON_IsNumber(duration_item)) {
        duration = duration_item->valueint;
    }

    auto on_item = cJSON_GetObjectItemCaseSensitive(*root, "on");
    if (cJSON_IsNumber(on_item)) {
        on = on_item->valueint;
    }

    auto off_item = cJSON_GetObjectItemCaseSensitive(*root, "off");
    if (cJSON_IsNumber(off_item)) {
        off = off_item->valueint;
    }

    return new LedAction{.state = state, .duration = duration, .on = on, .off = off};
}