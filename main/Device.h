#pragma once

#include "AudioPlayer.h"
#include "Controls.h"
#include "DeviceState.h"
#include "I2SRecordingDevice.h"
#include "MQTTConnection.h"
#include "Queue.h"

enum class DeviceAction { Click, LongClick };

class Device {
    struct Endpoint {
        string endpoint;
        sockaddr_in addr;
    };

    MQTTConnection& _mqtt_connection;
    Controls& _controls;
    Queue& _queue;
    DeviceState _state;
    // The speaker: esp-audio-support's player. Its port also sends the microphone, and its played-samples
    // tap feeds the recording device's echo canceller.
    AudioPlayer _player;
    I2SRecordingDevice _recording_device;
    vector<Endpoint> _remote_endpoints;
    uint8_t* _send_buffer;
    int32_t _next_packet_index{};
    Callback<void> _state_changed;

public:
    Device(MQTTConnection& mqtt_connection, Controls& controls, Queue& queue);

    // Once the network is up: starts the recording device and the player, and opens `udp_port`, which
    // the stream comes in on and the microphone goes out from.
    void begin(uint16_t udp_port);
    void identify();
    void set_volume(float volume);
    void set_enabled(bool enabled);
    void set_recording(bool recording);
    void set_red_led(LedAction* action);
    void set_green_led(LedAction* action);
    void add_endpoint(const string& endpoint);
    void remove_endpoint(const string& endpoint);
    void set_audio_configuration(const AudioConfiguration& config);
    void on_state_changed(function<void()> func) { _state_changed.add(func); }
    cJSON* get_state();

private:
    void begin_player(uint16_t udp_port);
    void update_playing();
    void send_action(DeviceAction action);
    void state_changed();
    void load_state();
    void save_state();
    void send_audio(Span<uint8_t> data);
};
