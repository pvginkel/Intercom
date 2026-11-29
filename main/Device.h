#pragma once

#include "AudioPlayer.h"
#include "Controls.h"
#include "DeviceState.h"
#include "I2SRecordingDevice.h"
#include "MQTTConnection.h"
#include "Mutex.h"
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
    // The app's task changes the endpoints while the AFE's fetch task sends to them.
    Mutex _endpoints_lock;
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
    vector<string> get_endpoints();
    float get_volume() const { return _state.volume; }
    bool is_recording() { return _recording_device.is_recording(); }
    // The AFE dump, for the bench's echo test (AfeDump). Not saved: off at boot.
    esp_err_t start_dump(const sockaddr_in& target) { return _recording_device.start_dump(target); }
    void stop_dump() { _recording_device.stop_dump(); }
    bool is_dumping() const { return _recording_device.is_dumping(); }
    sockaddr_in get_dump_target() { return _recording_device.get_dump_target(); }
    // The AFE's settings and the pre-AFE gain, for the bench: at runtime only, not saved. From any task
    // but the audio ones (I2SRecordingDevice).
    I2SRecordingDevice& get_recording_device() { return _recording_device; }
    // The speaker, for the bench's notch: at runtime only, not saved, until the next boot or
    // audio_config. Once begin() has run.
    AudioPlayer& get_player() { return _player; }
    const AudioConfiguration& get_audio_configuration() const { return _state.audio_config; }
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
