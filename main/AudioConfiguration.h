#pragma once

struct AudioConfiguration {
    float volume_scale_low{};
    float volume_scale_high{};
    bool enable_audio_processing{};
    uint32_t audio_buffer_ms{};
    uint8_t microphone_gain_bits{};
    bool recording_auto_volume_enabled{};
    float recording_smoothing_factor{};
    bool playback_auto_volume_enabled{};
    float playback_target_db{};
    // The player's notch on the case's resonance (esp-audio-support's PeakingFilter): 0 dB is off.
    float playback_notch_hz{};
    float playback_notch_db{};
    float playback_notch_q{};

    bool operator==(const AudioConfiguration &) const = default;
};
