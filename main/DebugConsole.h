#pragma once

#include <functional>
#include <memory>
#include <string>

#include "Queue.h"
#include "cJSON.h"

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
    };

private:
    struct StateRequest;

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

    int heap_command(int argc, char** argv);
    int tasks_command(int argc, char** argv);
    int state_command(int argc, char** argv);
    int audio_command(int argc, char** argv);
    int log_command(int argc, char** argv);
    int restart_command(int argc, char** argv);
};
