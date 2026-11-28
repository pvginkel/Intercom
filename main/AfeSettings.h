#pragma once

#include <string>

#include "esp_afe_config.h"

// What the AFE is created with that the bench changes on the console (the afe command), at runtime only:
// they are not saved, and each boot starts from the defaults. A change recreates the AFE
// (I2SRecordingDevice::set_afe_settings).
struct AfeSettings {
    // vc is AFE_TYPE_VC with AEC_MODE_VOIP_HIGH_PERF, fd AFE_TYPE_FD with AEC_MODE_FD_HIGH_PERF. Both
    // take the rest from these settings, and the WebRTC AGC.
    afe_type_t type;
    aec_nlp_level_t nlp_level;
    int filter_length;
    bool ns;
    bool agc;
    int agc_gain_db;
    // In -dBFS: 3 is -3 dBFS.
    int agc_target_dbfs;
    float linear_gain;

    // The defaults: esp-sr's for AFE_TYPE_VC, with what the firmware has always changed.
    static AfeSettings from_vc_defaults(const afe_config_t& config);

    // Changes the AFE configuration that afe_config_init() made for `type` to these settings.
    void apply(afe_config_t& config) const;

    // Sets `key` from the console's `value`; false, with why in `error`, when either is wrong.
    bool set(const char* key, const char* value, std::string& error);

    // A line per setting, "<key> <value>\n", as set() takes them.
    std::string format() const;

    // The keys and their values, for the console's help.
    static constexpr auto USAGE =
        "type vc|fd, nlp normal|aggr|veryaggr, filter <1..8>, ns on|off, agc on|off, agc_gain <0..90 dB>, "
        "agc_target <0..31, -dBFS>, linear_gain <0.1..10>";
};
