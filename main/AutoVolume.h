#pragma once

/**
 * One-channel automatic volume control (downward only) with
 *   - hold time            (stops gain "chatter" between syllables)
 *   - soft knee            (quadratic knee around the target)
 *   - per-sample gain ramp  (block-rate detection, sample-rate application: the
 *                            linear gain is interpolated across each block so it
 *                            never steps at a block boundary -- no zipper noise)
 *   - post limiter         (-0.1 dBFS hard clip, catches residual peaks)
 *
 * A static offset (the volume control) is always applied, even when the AGC
 * detector is disabled via set_enabled(false): disabling only freezes the
 * automatic attenuation, not the volume.
 */
class AutoVolume {
    // Attack time (ms)  – how fast attenuation ramps down
    static constexpr float ATTACK = MS2S(10.0f);
    // Release time (ms) – how fast it recovers
    static constexpr float RELEASE = MS2S(150.0f);
    // RMS window for level detection (ms)
    static constexpr float WINDOW = MS2S(20.0f);
    // Hold time after each attenuation burst (ms)
    static constexpr float HOLD = MS2S(80.0f);
    // Soft-knee half-width in dB (0 = hard)
    static constexpr float KNEE_DB = 6.0f;
    // Maximum attenuation (positive number, dB)
    static constexpr float MAX_ATTEN_DB = 24.0f;
    // Brick-wall peak limit (negative, dBFS)
    static constexpr float LIMITER_DB = -0.1f;

public:
    AutoVolume();

    /** Reset envelope and gain to unity + offset. Call at stream start. */
    void reset();

    /** In-place processing of a mono block of int16 samples. */
    void process_block(int16_t* buffer, size_t samples);

    /** Enable/disable the automatic attenuation. The static offset always applies. */
    void set_enabled(bool enabled) { _enabled = enabled; }

    float get_target_db() { return _target_db; }
    void set_target_db(float target_db) { _target_db = target_db; }
    float get_offset_db() { return _offset_db; }
    void set_offset_db(float offset_db) { _offset_db = offset_db; }

private:
    /* constants */
    const float _limiter_linear;

    bool _enabled = true;
    float _target_db = -18.0f;
    float _offset_db{};
    // RMS envelope (linear)
    float _envelope = 0.0f;
    // Applied automatic attenuation (dB, <= 0)
    float _gain_db = 0.0f;
    // Last applied output gain (attenuation + offset, linear); the ramp start point
    float _output_gain_linear = 1.0f;
    // Seconds left in hold
    float _hold_timer = 0.0f;
};
