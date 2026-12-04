#pragma once

#include <functional>
#include <memory>
#include <string>
#include <vector>

#include "AfeSettings.h"
#include "Queue.h"
#include "cJSON.h"
#include "lwip/sockets.h"

// A command console on the native USB (USB-Serial-JTAG), for development on the bench: an agent sends
// a line through the bench and reads the reply from the serial log. It runs on a task of its own,
// which blocks on its read while no line comes in, as on an intercom without a USB host.
//
// The device's state and its audio configuration belong to the app's task, so the commands that use
// them run their part there, through its queue, as the MQTT commands do.
class DebugConsole {
public:
    struct Handlers {
        // On the app's task: the state the device sends over MQTT, or nullptr before it has started.
        std::function<cJSON*()> get_state;
        // On the app's task: applies an audio configuration document, as an MQTT audio_config does.
        std::function<void(const std::string& json)> apply_audio_configuration;

        // On the app's task, as the MQTT commands of the same name do. They need the device to have
        // started, once the network is up.
        std::function<bool()> is_device_started;
        std::function<std::vector<std::string>()> get_endpoints;
        // An endpoint is <IPv4 address>:<port>, which the console has checked.
        std::function<void(const std::string& endpoint)> add_endpoint;
        std::function<void(const std::string& endpoint)> remove_endpoint;
        std::function<void(bool recording)> set_recording;
        std::function<bool()> is_recording;
        // Sets the volume, 0 to 1, and answers it after the clamp.
        std::function<float(float volume)> set_volume;
        std::function<float()> get_volume;
        // The notch on the speaker's resonance (esp-audio-support's AudioPlayer): at once, until the next
        // boot or audio_config, not saved. Setting answers whether it took the setting, and a refused one
        // leaves it as it was; a gain of 0 dB turns it off.
        std::function<bool(float frequency_hz, float gain_db, float q)> set_notch;
        std::function<void(float& frequency_hz, float& gain_db, float& q)> get_notch;

        // On the app's task: the AFE dump (AfeDump). The target is nullptr to stop it.
        std::function<esp_err_t(const sockaddr_in* target)> set_dump_target;
        // False while it is off.
        std::function<bool(sockaddr_in& target)> get_dump_target;

        // On the console's task: the AFE's settings, and the gain before it. Setting them recreates the
        // AFE and waits for it. They fail with ESP_ERR_INVALID_STATE until the device has started.
        std::function<esp_err_t(AfeSettings& settings, uint8_t& microphone_gain_bits)> get_afe_settings;
        std::function<esp_err_t(const AfeSettings& settings)> set_afe_settings;
        std::function<void(uint8_t bits)> set_microphone_gain_bits;

        // On the console's task: whether the recording device blanks the release of a long press
        // (ClickBlanker), at runtime only, not saved. It needs no started device.
        std::function<void(bool on)> set_click_blanking;
        std::function<bool()> is_click_blanking;

        // On the console's task: an edge of the push button, for the click blanker only (ButtonEdges::
        // simulate()).
        std::function<void(bool down)> simulate_button;
    };

private:
    struct StateRequest;
    struct Request;

    static constexpr size_t MAX_LINE_LENGTH = 128;

    Queue& _queue;
    Handlers _handlers;
    char _line[MAX_LINE_LENGTH]{};

public:
    explicit DebugConsole(Queue& queue) : _queue(queue) {}

    // Starts the console's task, which sets up the console and reads lines from then on.
    void begin(Handlers handlers);

private:
    void task_loop();
    esp_err_t setup();
    void run(const char* line);
    std::shared_ptr<StateRequest> fetch_state();
    bool run_on_device(std::function<std::string()> job);

    int heap_command(int argc, char** argv);
    int tasks_command(int argc, char** argv);
    int state_command(int argc, char** argv);
    int audio_command(int argc, char** argv);
    int log_command(int argc, char** argv);
    int restart_command(int argc, char** argv);
    int endpoint_command(int argc, char** argv);
    int recording_command(int argc, char** argv);
    int volume_command(int argc, char** argv);
    int notch_command(int argc, char** argv);
    int dump_command(int argc, char** argv);
    int afe_command(int argc, char** argv);
    int click_command(int argc, char** argv);
    int button_command(int argc, char** argv);
};
