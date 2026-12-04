#include "support.h"

#include "ClickBlanker.h"

#include <algorithm>

// Its lines are the recording's, and the bench's tools find them under the recording device's tag.
LOG_TAG(I2SRecordingDevice);

// Before the edge, for a click that comes before the contacts part and for a time base that is off by
// a little; after it, for the click and its ring.
static constexpr int64_t BEFORE_EDGE_FRAMES = 5 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
static constexpr int64_t AFTER_EDGE_FRAMES = 35 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
// Controls' long press, which starts a call while the button is down.
static constexpr uint32_t LONG_PRESS_US = CONFIG_DEVICE_LONG_PRESS_MS * 1000;
// What a peak of 0 logs, below the quietest sample a 16-bit stream has.
static constexpr int SILENCE_DBFS = -96;

ClickBlanker::ClickBlanker(const ButtonEdges& edges, int64_t mic_start_time)
    : _edges(edges), _mic_start_time(mic_start_time) {
    // From just under 1 to just over 0: the fade out at the start of the blanking. The fade in at its
    // end is the same, backwards.
    for (int i = 0; i < FADE_FRAMES; i++) {
        _fade[i] = 0.5f * (1 + cosf((float)M_PI * (i + 1) / (FADE_FRAMES + 1)));
    }
}

void ClickBlanker::start(int64_t first_frame) {
    _first_frame = first_frame;
    _window_count = 0;
    _history_start = first_frame;
    _history_end = first_frame;
    // What the ring overwrote between recordings was not this recording's.
    _ignore_lost = true;
}

void ClickBlanker::begin_block(int64_t block_start, bool enabled) {
    _block_start = block_start;

    uint32_t lost = 0;
    ButtonBurst burst;
    while (_edges.read(_sequence, burst, lost)) {
        add_window(burst, enabled);
    }

    if (lost && !_ignore_lost) {
        ESP_LOGW(TAG, "Lost %" PRIu32 " of the button's edges, which came in faster than they were read", lost);
    }
    _ignore_lost = false;
}

void ClickBlanker::add_window(const ButtonBurst& burst, bool enabled) {
    const auto edge = (burst.time_us - _mic_start_time) * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000000;
    // Before the recording.
    if (burst.time_us < _mic_start_time || edge < _first_frame) {
        return;
    }

    if (_window_count == WINDOWS) {
        ESP_LOGW(TAG,
                 "No room for the button's edge at frame %" PRId64 " of the recording; it is not blanked or logged",
                 edge - _first_frame);
        return;
    }

    auto& window = _windows[_window_count++];
    window = {
        .pressed = burst.pressed,
        .held_us = burst.held_us,
        .blank = false,
        .reason = nullptr,
        .edge = edge,
        .start = edge - BEFORE_EDGE_FRAMES,
        .end = edge + AFTER_EDGE_FRAMES,
    };

    if (!burst.pressed) {
        if (burst.held_us < LONG_PRESS_US) {
            window.reason = "short press";
        } else if (!enabled) {
            window.reason = "blanking off";
        } else {
            window.blank = true;
        }
    }

    // The blocks before this one were fed before the edge came in.
    window.blank_start = min(max(window.start, _block_start), window.end);
    window.blanked_end = window.blank_start;

    // Their part of the window, as far as the history holds it.
    const auto from = max({window.start, _history_start, _history_end - HISTORY_FRAMES});
    const auto to = min(window.end, _history_end);
    for (auto frame = from; frame < to; frame++) {
        const int32_t magnitude = abs((int32_t)_history[frame & (HISTORY_FRAMES - 1)]);
        window.peak = max(window.peak, magnitude);
    }
}

int16_t ClickBlanker::process_windows(int64_t frame, int16_t sample) {
    const int32_t magnitude = abs((int32_t)sample);
    auto gain = 1.0f;

    for (int i = 0; i < _window_count; i++) {
        auto& window = _windows[i];
        if (frame < window.start || frame >= window.end) {
            continue;
        }

        window.peak = max(window.peak, magnitude);

        if (window.blank && frame >= window.blank_start) {
            // The fades at both ends of what it blanks, which keep the blanking from clicking itself.
            const auto from_ends = min(frame - window.blank_start, window.end - 1 - frame);
            gain = min(gain, from_ends < FADE_FRAMES ? _fade[from_ends] : 0.0f);
            window.blanked_end = frame + 1;
        }
    }

    return gain < 1.0f ? (int16_t)(sample * gain) : sample;
}

void ClickBlanker::end_block(int64_t block_end, bool processed) {
    // A dropped block leaves a gap in the history.
    if (processed) {
        if (_block_start != _history_end) {
            _history_start = _block_start;
        }
        _history_end = block_end;
    }

    // In the order of their edges.
    int kept = 0;
    for (int i = 0; i < _window_count; i++) {
        if (_windows[i].end <= block_end) {
            log_window(_windows[i]);
        } else {
            _windows[kept++] = _windows[i];
        }
    }
    _window_count = kept;
}

void ClickBlanker::stop() {
    for (int i = 0; i < _window_count; i++) {
        log_window(_windows[i]);
    }
    _window_count = 0;
}

void ClickBlanker::log_window(const Window& window) {
    const auto frame = window.edge - _first_frame;
    const auto peak_dbfs = window.peak ? (int)lroundf(20 * log10f(window.peak / 32768.0f)) : SILENCE_DBFS;

    if (window.pressed) {
        ESP_LOGI(TAG, "Button pressed at frame %" PRId64 " of the recording: not blanked, peak %d dBFS", frame,
                 peak_dbfs);
    } else if (window.blank) {
        ESP_LOGI(TAG,
                 "Button released at frame %" PRId64 " of the recording, held %" PRIu32 " ms: blanked frames %" PRId64
                 "-%" PRId64 ", peak %d dBFS",
                 frame, window.held_us / 1000, window.blank_start - _first_frame, window.blanked_end - _first_frame,
                 peak_dbfs);
    } else {
        ESP_LOGI(TAG,
                 "Button released at frame %" PRId64 " of the recording, held %" PRIu32
                 " ms: not blanked (%s), peak %d dBFS",
                 frame, window.held_us / 1000, window.reason, peak_dbfs);
    }
}
