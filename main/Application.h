#pragma once

#include "ApplicationBase.h"
#include "Controls.h"
#include "DebugConsole.h"
#include "Device.h"

class Application : public ApplicationBase {
    // The stream comes in on this port, and the microphone goes out from it. The device advertises it as
    // its endpoint.
    static constexpr uint16_t UDP_PORT = 11106;

    Controls _controls;
    Device _device;
    DebugConsole _console;
    // Set on the app's task once the device has started, when the network is up.
    bool _device_started{};

public:
    Application();

protected:
    void do_begin() override;
    void do_ready() override;
    void do_process() override;
    void do_network_available() override;
    MQTTDeviceConfiguration get_device_configuration() override;
    int8_t get_wifi_max_tx_power() override;

private:
    void state_changed();
    void register_mqtt_callbacks();
    void apply_audio_configuration(const string& json);
    bool parse_audio_configuration(const string& json, AudioConfiguration& config);
    LedAction* parse_led_action(const string& data);
};
